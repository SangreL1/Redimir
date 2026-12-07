"""
Lectura automática de tickets de pesaje y certificados mediante Gemini Vision API.
Optimizado para comprobantes chilenos (Municipalidad, SOCOAL, básculas de camiones,
impresoras matriciales y fotos rotadas desde celular).
"""
import base64
import io
import json
import logging
import re
import urllib.error
import urllib.request

from django.conf import settings
from PIL import Image, ImageEnhance, ImageOps

logger = logging.getLogger(__name__)

TICKET_PROMPT = """Eres un sistema OCR experto en tickets y certificados de pesaje chilenos (báscula de camiones, rellenos sanitarios, municipalidades, SOCOAL, etc.).
La imagen puede estar rotada (90°, 180°, 270°), arrugada o impresa en impresora matricial. Léela cuidadosamente en cualquier orientación.

Extrae únicamente los siguientes campos en formato JSON válido:
{
  "numero_ticket": "string o null. Ej: en 'N° PESAJE: 56549' -> '56549'; en 'Ticket de Pesaje N°155019' -> '155019'. Solo el número/código del ticket o pesaje, sin 'N°' ni espacios.",
  "peso_neto_kg": "number o null. El peso NETO en kilogramos (ej: 'P.Neto: 26070 kg' -> 26070; 'Neto: 510' o 'Neto S/Envases: 510' o 'Neto Corregido: 510' -> 510). ¡ATENCIÓN! En Chile el punto (.) suele ser separador de miles (ej: 3.420 son 3420 kg, NO 3.42 kg). Si el peso aparece en toneladas o con decimales claros, conviértelo o entrega el valor en kg.",
  "fecha": "string YYYY-MM-DD o null. Ej: '03-11-2026' -> '2026-11-03', '18/11/26' -> '2026-11-18'.",
  "hora": "string HH:MM o null. Ej: '12:03' o '15:40'.",
  "producto": "string o null. Ej: 'Escombros', 'RSD', 'Basura', 'Reciclaje'.",
  "emisor_destino": "string o null. Nombre de la empresa o municipalidad emisora del ticket (ej: 'Ilustre Municipalidad de Calama', 'SOCOAL SPA').",
  "empresa_cliente": "string o null. Empresa cliente o generadora si aparece (ej: 'ENAEX', 'Redimir').",
  "operador": "string o null. Nombre del operador o chofer si aparece (omitir si dice 'Generico').",
  "patente": "string o null."
}
Responde SOLO con el JSON."""


def _preparar_archivo_para_ia(uploaded_file):
    """
    Preprocesa la imagen (corrige rotación EXIF, redimensiona a máx 1800px,
    mejora nitidez y contraste para tinta matricial) o lee el PDF directo.
    Retorna (mime_type, base64_data).
    """
    uploaded_file.seek(0)
    raw = uploaded_file.read()
    content_type = (getattr(uploaded_file, 'content_type', '') or '').lower()
    nombre = (getattr(uploaded_file, 'name', '') or '').lower()

    if content_type == 'application/pdf' or nombre.endswith('.pdf'):
        return 'application/pdf', base64.b64encode(raw).decode('utf-8')

    with Image.open(io.BytesIO(raw)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode != 'RGB':
            img = img.convert('RGB')
        img.thumbnail((1800, 1800), Image.Resampling.LANCZOS)
        img = ImageEnhance.Contrast(img).enhance(1.1)
        img = ImageEnhance.Sharpness(img).enhance(1.3)
        buf = io.BytesIO()
        img.save(buf, format='JPEG', quality=88, optimize=True)
        return 'image/jpeg', base64.b64encode(buf.getvalue()).decode('utf-8')


def _mapear_destino(emisor_destino):
    """Mapea el emisor detectado a los valores de destino de Escombros / RSD."""
    if not emisor_destino:
        return None
    txt = emisor_destino.lower()
    if 'socoal' in txt or 'socsal' in txt:
        return 'socsal'
    if 'municipalidad' in txt or 'calama' in txt:
        return 'municipalidad'
    if 'rescon' in txt:
        return 'rescon'
    if 'esavi' in txt:
        return 'esavi'
    if 'relleno' in txt:
        return 'relleno_regional'
    return None


def _limpiar_numero_ticket(val):
    if val is None:
        return ''
    s = str(val).strip()
    s = re.sub(r'^(?:N[°ºo]?\.?\s*)', '', s, flags=re.IGNORECASE).strip()
    return s


def _limpiar_peso(val):
    if val is None or val == '':
        return None
    if isinstance(val, (int, float)):
        return round(float(val), 2)
    s = str(val).lower().replace('kg', '').strip()
    s = s.replace(' ', '')
    # Si tiene formato miles chileno ej. "26.070" o "3.420" (3 dígitos tras el punto y sin coma)
    if re.match(r'^\d{1,3}(\.\d{3})+$', s):
        s = s.replace('.', '')
    else:
        s = s.replace(',', '.')
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def leer_ticket_con_ia(uploaded_file):
    """
    Envía la imagen o PDF del ticket a Gemini Vision y devuelve un dict normalizado.
    Lanza ValueError si falta configuración o la respuesta es inválida.
    """
    api_key = getattr(settings, 'GEMINI_API_KEY', '')
    if not api_key:
        raise ValueError("GEMINI_API_KEY no está configurada en el servidor.")

    model = getattr(settings, 'GEMINI_MODEL', 'gemini-3.5-flash-lite')
    mime_type, b64_data = _preparar_archivo_para_ia(uploaded_file)

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "contents": [{
            "parts": [
                {"text": TICKET_PROMPT},
                {"inline_data": {"mime_type": mime_type, "data": b64_data}},
            ]
        }],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode('utf-8'),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        err_txt = exc.read().decode('utf-8', errors='ignore')
        logger.error("Error HTTP Gemini (%s): %s", exc.code, err_txt[:300])
        raise ValueError(f"Error al consultar Gemini ({exc.code}).")
    except Exception as exc:
        logger.error("Error de conexión Gemini: %s", exc)
        raise ValueError("No se pudo conectar con el servicio de IA.")

    try:
        raw_text = body["candidates"][0]["content"]["parts"][0]["text"].strip()
        if raw_text.startswith("```"):
            raw_text = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw_text, flags=re.DOTALL).strip()
        parsed = json.loads(raw_text)
    except Exception as exc:
        logger.error("Respuesta IA no parseable: %s", exc)
        raise ValueError("La IA no pudo interpretar el ticket. Ingresa los datos manualmente.")

    numero_ticket = _limpiar_numero_ticket(parsed.get("numero_ticket"))
    peso_neto = _limpiar_peso(parsed.get("peso_neto_kg"))
    fecha = parsed.get("fecha") or None
    hora = parsed.get("hora") or None
    if fecha and not re.match(r'^\d{4}-\d{2}-\d{2}$', str(fecha)):
        fecha = None
    if hora and not re.match(r'^\d{2}:\d{2}$', str(hora)):
        hora = None

    emisor = parsed.get("emisor_destino") or None
    operador = parsed.get("operador") or None
    if operador and operador.strip().lower() in ('generico', 'genérico', 'n/a'):
        operador = None

    return {
        "numero_ticket": numero_ticket,
        "peso_neto_kg": peso_neto,
        "fecha": fecha,
        "hora": hora,
        "producto": parsed.get("producto") or None,
        "emisor_destino": emisor,
        "destino_sugerido": _mapear_destino(emisor),
        "empresa_cliente": parsed.get("empresa_cliente") or None,
        "operador": operador,
        "patente": parsed.get("patente") or None,
    }
