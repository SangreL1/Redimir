import os
import re
import json
import datetime
import io
from decimal import Decimal
from urllib.parse import urlencode
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from openpyxl.drawing.image import Image as OpenpyxlImage
from PIL import Image as PILImage, ImageOps

from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.contrib import messages
from django.http import HttpResponse, JsonResponse
from django.db.models import Q, Sum, Case, When, Value, IntegerField
from django.core.paginator import Paginator
from django.utils import timezone

from .models import (
    TicketRetiro, DetalleMaterialTicket, CatalogoMaterialRetiro,
    FotoRegistroRSD, FotoRegistroEscombros, FotoRegistroReciclables,
)
from .forms import TicketRetiroForm, DetalleMaterialTicketForm
from apps.empresas.models import Empresa
from apps.usuarios.models import Usuario


def _obtener_lista_operadores():
    try:
        ops_qs = Usuario.objects.filter(is_active=True).filter(
            Q(rol__in=['operador', 'recolector', 'admin', 'gerencia']) | Q(is_staff=True)
        ).order_by('nombre', 'apellido')
        lista = [u.nombre_completo for u in ops_qs if u.nombre_completo]
        ops_previos = list(TicketRetiro.objects.exclude(operador_responsable='').values_list('operador_responsable', flat=True).distinct())
        return sorted(list(set(lista + [o.strip() for o in ops_previos if o and o.strip()])))
    except Exception:
        return []


def _sincronizar_edp_ticket(ticket, usuario=None):
    """Sincroniza el Estado de Pago del mes correspondiente al ticket de retiro."""
    try:
        if ticket and ticket.empresa and ticket.fecha:
            import calendar, datetime
            from apps.empresas.models import actualizar_o_crear_edp_empresa
            y, m = ticket.fecha.year, ticket.fecha.month
            _, last_d = calendar.monthrange(y, m)
            p_ini = datetime.date(y, m, 1)
            p_fin = datetime.date(y, m, last_d)
            actualizar_o_crear_edp_empresa(ticket.empresa, periodo_inicio=p_ini, periodo_fin=p_fin, usuario=usuario)
    except Exception:
        pass


def _serializar_detalles_ticket(ticket):
    """Serializa los detalles de un TicketRetiro para precargar el formulario de retiro."""
    detalles = []
    for det in ticket.detalles.select_related('material').all().order_by('id'):
        is_custom = bool(det.descripcion_otro or (det.material and det.material.nombre == 'Otro (Especificar)'))
        detalles.append({
            'material_id': 'otro' if is_custom else det.material.id,
            'es_otro': is_custom,
            'descripcion_otro': det.descripcion_otro,
            'peso_kg': det.peso_kg,
            'cantidad_unidades': det.cantidad_unidades,
            'observaciones': det.observaciones,
        })
    return detalles


def _es_admin(user):
    if not user or not user.is_authenticated:
        return False
    return (
        getattr(user, 'rol', '') in ('admin', 'gerencia', 'superadmin')
        or getattr(user, 'is_staff', False)
        or getattr(user, 'is_superuser', False)
        or (hasattr(user, 'es_admin') and user.es_admin())
    )


@login_required
def retiros_lista(request):
    """
    Bandeja de Tickets y Retiros de Residuos.
    Multi-empresa: Los administradores ven todas las empresas; usuarios de empresa ven la suya.
    Mantiene los filtros activos en sesión hasta que el usuario pulse Limpiar.
    """
    claves_filtro = (
        'q', 'empresa', 'faena', 'tipo_servicio', 'tipo_residuo',
        'fecha_desde', 'fecha_hasta', 'desde', 'hasta', 'orden', 'page'
    )
    if request.GET.get('limpiar') == '1':
        request.session.pop('retiros_filtros', None)
        return redirect('retiros-lista')

    if request.GET:
        filtros_activos = {
            k: v.strip()
            for k, v in request.GET.items()
            if k in claves_filtro and v and v.strip()
        }
        if filtros_activos:
            request.session['retiros_filtros'] = filtros_activos
        else:
            request.session.pop('retiros_filtros', None)
    elif request.session.get('retiros_filtros'):
        qs_guardada = urlencode(request.session['retiros_filtros'])
        return redirect(f"{reverse('retiros-lista')}?{qs_guardada}")

    # Ordenamiento (por defecto: últimos ingresados al sistema primero)
    orden = request.GET.get('orden', 'recientes').strip()
    if orden == 'fecha_desc':
        order_fields = ('-fecha', '-id')
    elif orden == 'fecha_asc':
        order_fields = ('fecha', 'id')
    else:
        orden = 'recientes'
        order_fields = ('-id',)

    tickets = TicketRetiro.objects.select_related('empresa').prefetch_related('detalles__material').all().order_by(*order_fields)

    # Restricción multi-empresa
    if getattr(request.user, 'rol', '') == 'empresa' and getattr(request.user, 'empresa', None):
        tickets = tickets.filter(empresa=request.user.empresa)

    # Filtros
    q = request.GET.get('q', '').strip()
    empresa_id = request.GET.get('empresa', '').strip()
    faena_f = request.GET.get('faena', '').strip()
    servicio_f = request.GET.get('tipo_servicio', '').strip()
    residuo_f = request.GET.get('tipo_residuo', '').strip()
    desde_f = request.GET.get('desde', '').strip() or request.GET.get('fecha_desde', '').strip()
    hasta_f = request.GET.get('hasta', '').strip() or request.GET.get('fecha_hasta', '').strip()

    if q:
        tickets = tickets.filter(
            Q(numero_ticket__icontains=q) |
            Q(observaciones__icontains=q) |
            Q(empresa__nombre__icontains=q) |
            Q(faena_area__icontains=q) |
            Q(operador_responsable__icontains=q)
        )
    if empresa_id:
        tickets = tickets.filter(empresa_id=empresa_id)
    if faena_f:
        tickets = tickets.filter(faena_area__icontains=faena_f)
    if servicio_f:
        tickets = tickets.filter(tipo_servicio__icontains=servicio_f)
    if residuo_f:
        tickets = tickets.filter(tipo_residuo__icontains=residuo_f)
    if desde_f:
        tickets = tickets.filter(fecha__gte=desde_f)
    if hasta_f:
        tickets = tickets.filter(fecha__lte=hasta_f)

    # Listas para opciones de filtros
    empresa_seleccionada_obj = None
    if getattr(request.user, 'rol', '') == 'empresa' and getattr(request.user, 'empresa', None):
        empresas_list = [request.user.empresa]
        empresa_seleccionada_obj = request.user.empresa
    else:
        empresas_list = Empresa.objects.filter(activa=True).order_by('nombre')
        if empresa_id:
            empresa_seleccionada_obj = Empresa.objects.filter(id=empresa_id).first()

    # Si hay una empresa seleccionada, listar sus servicios predeterminados + los registrados
    if empresa_seleccionada_obj:
        servs_base = list(empresa_seleccionada_obj.get_servicios_predeterminados_list())
        servs_db = list(TicketRetiro.objects.filter(empresa=empresa_seleccionada_obj).values_list('tipo_servicio', flat=True).exclude(tipo_servicio__isnull=True).exclude(tipo_servicio='').distinct())
        servicios_list = sorted(list(set(servs_base + servs_db)))
    else:
        servicios_db = list(TicketRetiro.objects.values_list('tipo_servicio', flat=True).exclude(tipo_servicio__isnull=True).exclude(tipo_servicio='').distinct())
        servicios_list = sorted(list(set(servicios_db + Empresa.SERVICIOS_ESTANDAR)))

    # Mapa de servicios por empresa para actualización dinámica en JS
    empresas_servicios_map = {
        str(emp.id): emp.get_servicios_predeterminados_list()
        for emp in empresas_list
    }

    residuos_list = TicketRetiro.objects.values_list('tipo_residuo', flat=True).exclude(tipo_residuo__isnull=True).exclude(tipo_residuo='').distinct().order_by('tipo_residuo')

    total_tickets = tickets.count()
    total_kilos = tickets.aggregate(total=Sum('peso_total_ticket'))['total'] or Decimal('0.00')

    detalles_qs = DetalleMaterialTicket.objects.filter(ticket__in=tickets)
    total_desglose = detalles_qs.aggregate(total=Sum('peso_kg'))['total'] or Decimal('0.00')
    total_unidades = detalles_qs.aggregate(total=Sum('cantidad_unidades'))['total'] or Decimal('0.00')

    kilos_reciclaje = detalles_qs.filter(material__categoria__icontains='recicl').aggregate(total=Sum('peso_kg'))['total'] or Decimal('0.00')
    kilos_maderas = detalles_qs.filter(material__categoria__icontains='valori').aggregate(total=Sum('peso_kg'))['total'] or Decimal('0.00')
    kilos_domesticos = detalles_qs.filter(material__categoria__icontains='gene').aggregate(total=Sum('peso_kg'))['total'] or Decimal('0.00')

    tickets_con_respaldo = tickets.exclude(respaldo_ticket='').exclude(respaldo_ticket__isnull=True).count()
    pct_respaldo = round((tickets_con_respaldo / total_tickets * 100), 1) if total_tickets > 0 else 0

    kpis = {
        'total_tickets': total_tickets,
        'total_kilos_ticket': total_kilos,
        'total_kilos_desglose': total_desglose,
        'total_unidades': total_unidades,
    }

    paginator = Paginator(tickets, 25)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    context = {
        'page_obj': page_obj,
        'is_paginated': page_obj.has_other_pages(),
        'tickets': page_obj,
        'kpis': kpis,
        'total_tickets': total_tickets,
        'total_kilos': total_kilos,
        'total_desglose': total_desglose,
        'total_unidades': total_unidades,
        'kilos_reciclaje': kilos_reciclaje,
        'kilos_maderas': kilos_maderas,
        'kilos_domesticos': kilos_domesticos,
        'pct_respaldo': pct_respaldo,
        'empresas': empresas_list,
        'empresas_list': empresas_list,
        'servicios_list': servicios_list,
        'residuos_list': residuos_list,
        'empresas_servicios_json': json.dumps(empresas_servicios_map),
        'filtros': {
            'q': q,
            'empresa': empresa_id,
            'faena': faena_f,
            'tipo_servicio': servicio_f,
            'tipo_residuo': residuo_f,
            'desde': desde_f,
            'hasta': hasta_f,
            'orden': orden,
        }
    }
    return render(request, 'servicios/retiros_lista.html', context)


def asegurar_catalogo_residuos():
    """
    Garantiza que el catálogo de materiales contenga todos los residuos habituales
    de la matriz de Enaex con sus unidades y factores de conversión a kg.
    """
    if CatalogoMaterialRetiro.objects.filter(activo=True).count() >= 24:
        return
    materiales = [
        ("Cartón", "Reciclaje", "kg", Decimal('0.00'), 1),
        ("Papel", "Reciclaje", "kg", Decimal('0.00'), 2),
        ("Botellas Plásticas / PET", "Reciclaje", "kg", Decimal('0.00'), 3),
        ("Film", "Reciclaje", "kg", Decimal('0.00'), 4),
        ("Latas de Aluminio", "Reciclaje", "kg", Decimal('0.00'), 5),
        ("Zuncho", "Metales", "kg", Decimal('0.00'), 6),
        ("Chatarra / Metales", "Metales", "kg", Decimal('0.00'), 7),
        ("Vidrio", "Reciclaje", "kg", Decimal('0.00'), 8),
        ("PP (Polipropileno)", "Reciclaje", "kg", Decimal('0.00'), 9),
        ("Barras de Perforación", "Metales", "kg", Decimal('0.00'), 10),
        ("Pallets", "Madera", "kg_un", Decimal('20.00'), 11),
        ("Pallets en Mal Estado", "Madera", "kg_un", Decimal('20.00'), 12),
        ("Pallets Plásticos", "Reciclaje", "kg_un", Decimal('15.00'), 13),
        ("Carretes de Madera", "Madera", "kg_un", Decimal('5.50'), 14),
        ("Carretes Plásticos", "Reciclaje", "kg_un", Decimal('2.50'), 15),
        ("Carretes Plásticos APD", "Reciclaje", "kg_un", Decimal('0.50'), 16),
        ("Tambores", "Envases", "kg_un", Decimal('10.00'), 17),
        ("Tambor Metálico", "Envases", "kg_un", Decimal('10.00'), 18),
        ("Tambores 50 Litros", "Envases", "kg_un", Decimal('2.50'), 19),
        ("Bidones 20 Litros", "Envases", "kg_un", Decimal('1.00'), 20),
        ("Bidones 25 Litros", "Envases", "kg_un", Decimal('1.20'), 21),
        ("Residuos Domésticos / Asimilables", "Domestico", "kg", Decimal('0.00'), 22),
        ("Residuos Generales / Mixto", "Otro", "kg", Decimal('0.00'), 23),
        ("Escombros / RESCON", "Otro", "kg", Decimal('0.00'), 24),
        ("Descarga y Acopio", "Otro", "kg", Decimal('0.00'), 25),
        ("Otro (Especificar)", "Otro", "kg", Decimal('0.00'), 99),
    ]
    for nombre, cat, um, factor, orden in materiales:
        mat = CatalogoMaterialRetiro.objects.filter(nombre__iexact=nombre).first()
        if not mat and nombre == "Residuos Generales / Mixto":
            mat = CatalogoMaterialRetiro.objects.filter(nombre__iexact="Residuos Generales").first()
        if mat:
            mat.nombre = nombre
            mat.categoria = cat
            mat.unidad_medida = um
            mat.peso_unitario_kg = factor
            mat.orden = orden
            mat.activo = True
            mat.save()
        else:
            CatalogoMaterialRetiro.objects.create(
                nombre=nombre,
                categoria=cat,
                unidad_medida=um,
                peso_unitario_kg=factor,
                orden=orden,
                activo=True
            )


def obtener_catalogo_ordenado():
    """
    Retorna los materiales ordenados lógicamente por grupo prioritario:
    1. Reciclaje, 2. Madera (Pallets/Carretes), 3. Envases (Tambores/Bidones),
    4. Metales, 5. Basura / Doméstico, 6. Otros Residuos (Escombros, etc.)
    """
    asegurar_catalogo_residuos()
    return CatalogoMaterialRetiro.objects.filter(activo=True).annotate(
        cat_order=Case(
            When(categoria='Reciclaje', then=Value(1)),
            When(categoria='Madera', then=Value(2)),
            When(categoria='Envases', then=Value(3)),
            When(categoria='Metales', then=Value(4)),
            When(categoria='Domestico', then=Value(5)),
            When(categoria='Otro', then=Value(6)),
            default=Value(7),
            output_field=IntegerField()
        )
    ).order_by('cat_order', 'orden', 'nombre')


@login_required
def retiro_crear(request):
    """
    Ingreso de nuevo retiro con desglose dinámico de materiales.
    """
    materiales_catalogo = obtener_catalogo_ordenado()

    if getattr(request.user, 'rol', '') == 'empresa' and getattr(request.user, 'empresa', None):
        empresas_disponibles = [request.user.empresa]
        empresa_default = request.user.empresa
    else:
        empresas_disponibles = Empresa.objects.filter(activa=True).order_by('nombre')
        empresa_param = request.GET.get('empresa')
        if empresa_param:
            emp_match = Empresa.objects.filter(pk=empresa_param, activa=True).first()
            empresa_default = emp_match or empresas_disponibles.first()
        else:
            empresa_default = empresas_disponibles.first()

    detalles_copiados = []
    ticket_copiado = None

    if request.method == 'POST':
        form = TicketRetiroForm(request.POST, request.FILES)
        if form.is_valid():
            ticket = form.save(commit=False)
            if getattr(request.user, 'rol', '') == 'empresa':
                ticket.empresa = request.user.empresa
            ticket.usuario_registro = request.user
            ticket.save()

            # Guardar líneas dinámicas de materiales
            mat_ids = request.POST.getlist('material_id[]')
            pesos = request.POST.getlist('peso_kg[]')
            cantidades = request.POST.getlist('cantidad_unidades[]')
            observaciones_items = request.POST.getlist('obs_detalle[]')
            descripciones_otro = request.POST.getlist('descripcion_otro[]')

            for i in range(len(mat_ids)):
                mat_id = mat_ids[i]
                if not mat_id:
                    continue

                desc_otro_val = descripciones_otro[i].strip() if i < len(descripciones_otro) else ''

                if str(mat_id).lower() == 'otro':
                    mat_obj = CatalogoMaterialRetiro.objects.filter(nombre__iexact="Otro (Especificar)").first()
                    if not mat_obj:
                        mat_obj = CatalogoMaterialRetiro.objects.create(
                            nombre="Otro (Especificar)",
                            categoria="Otro",
                            unidad_medida="kg",
                            peso_unitario_kg=Decimal('0.00'),
                            orden=99,
                            activo=True
                        )
                else:
                    try:
                        mat_obj = CatalogoMaterialRetiro.objects.get(pk=mat_id)
                    except CatalogoMaterialRetiro.DoesNotExist:
                        continue

                peso_val = Decimal('0.00')
                if i < len(pesos) and pesos[i].strip():
                    try:
                        peso_val = Decimal(pesos[i].strip())
                    except Exception:
                        peso_val = Decimal('0.00')

                cant_val = None
                if i < len(cantidades) and cantidades[i].strip():
                    try:
                        cant_val = Decimal(cantidades[i].strip())
                    except Exception:
                        cant_val = None

                obs_val = observaciones_items[i].strip() if i < len(observaciones_items) else ''

                # Conversión automática de unidades a kg si no se ingresó peso
                if (peso_val == 0 or not peso_val) and cant_val and cant_val > 0 and getattr(mat_obj, 'peso_unitario_kg', 0) > 0:
                    peso_val = round(cant_val * mat_obj.peso_unitario_kg, 2)

                if (peso_val and peso_val > 0) or (cant_val and cant_val > 0) or desc_otro_val:
                    DetalleMaterialTicket.objects.create(
                        ticket=ticket,
                        material=mat_obj,
                        descripcion_otro=desc_otro_val,
                        peso_kg=peso_val,
                        cantidad_unidades=cant_val,
                        observaciones=obs_val
                    )

            # Sincronización automática con el Estado de Pago del mes
            _sincronizar_edp_ticket(ticket, request.user)

            messages.success(request, f"✅ Ticket N° {ticket.numero_ticket} registrado exitosamente.")
            return redirect('retiro-detalle', pk=ticket.pk)
        else:
            messages.error(request, "⚠️ Por favor corrige los errores en el formulario.")
    else:
        copiar_param = request.GET.get('copiar', '').strip()
        if copiar_param:
            qs_copia = TicketRetiro.objects.select_related('empresa').prefetch_related('detalles__material')
            if getattr(request.user, 'rol', '') == 'empresa' and getattr(request.user, 'empresa', None):
                qs_copia = qs_copia.filter(empresa=request.user.empresa)
            if copiar_param == 'ultimo':
                ticket_copiado = qs_copia.order_by('-id').first()
            elif copiar_param.isdigit():
                ticket_copiado = qs_copia.filter(pk=int(copiar_param)).first()

        if ticket_copiado:
            form = TicketRetiroForm(initial={
                'empresa': ticket_copiado.empresa,
                'fecha': ticket_copiado.fecha,
                'faena_area': ticket_copiado.faena_area,
                'operador_responsable': ticket_copiado.operador_responsable,
                'tipo_servicio': ticket_copiado.tipo_servicio,
                'tipo_residuo': ticket_copiado.tipo_residuo,
                'peso_total_ticket': ticket_copiado.peso_total_ticket,
                'observaciones': ticket_copiado.observaciones,
            })
            detalles_copiados = _serializar_detalles_ticket(ticket_copiado)
            origen_txt = "último retiro" if copiar_param == 'ultimo' else "retiro seleccionado"
            messages.info(
                request,
                f"📋 Se copiaron los datos del {origen_txt} (Ticket #{ticket_copiado.numero_ticket} — {ticket_copiado.empresa.nombre}). "
                f"Ingresa el nuevo N° de Ticket Báscula y adjunta el comprobante."
            )
        else:
            if copiar_param:
                messages.warning(request, "No se encontró un retiro previo para copiar.")
            servicios_default = empresa_default.get_servicios_predeterminados_list() if empresa_default else Empresa.SERVICIOS_ESTANDAR
            form = TicketRetiroForm(initial={
                'fecha': timezone.now().date(),
                'empresa': empresa_default,
                'tipo_residuo': 'Reciclaje',
                'tipo_servicio': servicios_default[0] if servicios_default else 'Áreas Productivas'
            })

    empresas_servicios_map = {
        str(emp.id): emp.get_servicios_predeterminados_list()
        for emp in empresas_disponibles
    }

    return render(request, 'servicios/retiro_form.html', {
        'form': form,
        'materiales_catalogo': materiales_catalogo,
        'empresas': empresas_disponibles,
        'empresas_disponibles': empresas_disponibles,
        'empresas_servicios_json': json.dumps(empresas_servicios_map),
        'lista_operadores': _obtener_lista_operadores(),
        'modo_edicion': False,
        'detalles_existentes': detalles_copiados,
        'ticket_copiado': ticket_copiado,
    })


@login_required
def retiro_editar(request, pk):
    """
    Edición de un ticket existente y actualización de sus materiales.
    """
    ticket = get_object_or_404(TicketRetiro, pk=pk)
    materiales_catalogo = obtener_catalogo_ordenado()

    if getattr(request.user, 'rol', '') == 'empresa' and getattr(request.user, 'empresa', None):
        if ticket.empresa != request.user.empresa:
            messages.error(request, "Sin permisos para editar retiros de otra empresa.")
            return redirect('retiros-lista')
        empresas_disponibles = [request.user.empresa]
    else:
        empresas_disponibles = Empresa.objects.filter(activa=True).order_by('nombre')

    if request.method == 'POST':
        form = TicketRetiroForm(request.POST, request.FILES, instance=ticket)
        if form.is_valid():
            ticket = form.save()

            # Reemplazar líneas de desglose
            ticket.detalles.all().delete()

            mat_ids = request.POST.getlist('material_id[]')
            pesos = request.POST.getlist('peso_kg[]')
            cantidades = request.POST.getlist('cantidad_unidades[]')
            observaciones_items = request.POST.getlist('obs_detalle[]')
            descripciones_otro = request.POST.getlist('descripcion_otro[]')

            for i in range(len(mat_ids)):
                mat_id = mat_ids[i]
                if not mat_id:
                    continue

                desc_otro_val = descripciones_otro[i].strip() if i < len(descripciones_otro) else ''

                if str(mat_id).lower() == 'otro':
                    mat_obj = CatalogoMaterialRetiro.objects.filter(nombre__iexact="Otro (Especificar)").first()
                    if not mat_obj:
                        mat_obj = CatalogoMaterialRetiro.objects.create(
                            nombre="Otro (Especificar)",
                            categoria="Otro",
                            unidad_medida="kg",
                            peso_unitario_kg=Decimal('0.00'),
                            orden=99,
                            activo=True
                        )
                else:
                    try:
                        mat_obj = CatalogoMaterialRetiro.objects.get(pk=mat_id)
                    except CatalogoMaterialRetiro.DoesNotExist:
                        continue

                peso_val = Decimal('0.00')
                if i < len(pesos) and pesos[i].strip():
                    try:
                        peso_val = Decimal(pesos[i].strip())
                    except Exception:
                        peso_val = Decimal('0.00')

                cant_val = None
                if i < len(cantidades) and cantidades[i].strip():
                    try:
                        cant_val = Decimal(cantidades[i].strip())
                    except Exception:
                        cant_val = None

                obs_val = observaciones_items[i].strip() if i < len(observaciones_items) else ''

                # Conversión automática de unidades a kg si no se ingresó peso
                if (peso_val == 0 or not peso_val) and cant_val and cant_val > 0 and getattr(mat_obj, 'peso_unitario_kg', 0) > 0:
                    peso_val = round(cant_val * mat_obj.peso_unitario_kg, 2)

                if (peso_val and peso_val > 0) or (cant_val and cant_val > 0) or desc_otro_val:
                    DetalleMaterialTicket.objects.create(
                        ticket=ticket,
                        material=mat_obj,
                        descripcion_otro=desc_otro_val,
                        peso_kg=peso_val,
                        cantidad_unidades=cant_val,
                        observaciones=obs_val
                    )

            # Sincronización automática con el Estado de Pago del mes
            _sincronizar_edp_ticket(ticket, request.user)

            messages.success(request, f"✅ Ticket N° {ticket.numero_ticket} actualizado correctamente.")
            return redirect('retiro-detalle', pk=ticket.pk)
        else:
            messages.error(request, "⚠️ Error al guardar las modificaciones.")
    else:
        form = TicketRetiroForm(instance=ticket)

    detalles_existentes = _serializar_detalles_ticket(ticket)

    empresas_servicios_map = {
        str(emp.id): emp.get_servicios_predeterminados_list()
        for emp in empresas_disponibles
    }

    return render(request, 'servicios/retiro_form.html', {
        'form': form,
        'ticket': ticket,
        'detalles_existentes': detalles_existentes,
        'materiales_catalogo': materiales_catalogo,
        'empresas': empresas_disponibles,
        'empresas_disponibles': empresas_disponibles,
        'empresas_servicios_json': json.dumps(empresas_servicios_map),
        'lista_operadores': _obtener_lista_operadores(),
        'modo_edicion': True,
    })


@login_required
def retiro_detalle(request, pk):
    """
    Ficha de detalle técnico del ticket con visor de comprobante y desglose.
    """
    ticket = get_object_or_404(
        TicketRetiro.objects.select_related('empresa', 'usuario_registro').prefetch_related('detalles__material'),
        pk=pk
    )

    if getattr(request.user, 'rol', '') == 'empresa' and getattr(request.user, 'empresa', None):
        if ticket.empresa != request.user.empresa:
            messages.error(request, "Acceso no permitido.")
            return redirect('retiros-lista')

    detalles = list(ticket.detalles.all())
    peso_total = float(ticket.peso_total_ticket or 1.0)
    for d in detalles:
        d.porcentaje = round((float(d.peso_kg) / peso_total * 100), 1) if peso_total > 0 else 0

    return render(request, 'servicios/retiro_detalle.html', {
        'ticket': ticket,
        'detalles': detalles,
    })


@login_required
def retiro_eliminar(request, pk):
    """
    Eliminación de ticket.
    """
    ticket = get_object_or_404(TicketRetiro, pk=pk)

    if not _es_admin(request.user):
        messages.error(request, "Solo administradores pueden eliminar tickets.")
        return redirect('retiros-lista')

    numero = ticket.numero_ticket
    if request.method == 'POST':
        empresa_ref = ticket.empresa
        fecha_ref = ticket.fecha
        ticket.delete()
        try:
            if empresa_ref and fecha_ref:
                import calendar, datetime
                from apps.empresas.models import actualizar_o_crear_edp_empresa
                y, m = fecha_ref.year, fecha_ref.month
                _, last_d = calendar.monthrange(y, m)
                actualizar_o_crear_edp_empresa(empresa_ref, periodo_inicio=datetime.date(y, m, 1), periodo_fin=datetime.date(y, m, last_d), usuario=request.user)
        except Exception:
            pass
        messages.success(request, f"🗑️ Ticket N° {numero} eliminado exitosamente.")
        return redirect('retiros-lista')

    return render(request, 'servicios/retiro_confirmar_eliminar.html', {'ticket': ticket})


@login_required
def retiros_informe(request):
    """
    Generador de Informes Matriz de Residuos por Empresa y Fecha.
    """
    empresa_id = request.GET.get('empresa', '').strip()
    faena = request.GET.get('faena', '').strip()
    tipo_servicio = request.GET.get('tipo_servicio', '').strip()
    tipo_residuo = request.GET.get('tipo_residuo', '').strip()
    desde = request.GET.get('desde', '').strip() or request.GET.get('fecha_desde', '').strip()
    hasta = request.GET.get('hasta', '').strip() or request.GET.get('fecha_hasta', '').strip()

    qs = TicketRetiro.objects.select_related('empresa').prefetch_related('detalles__material').all().order_by('fecha', 'id')

    if getattr(request.user, 'rol', '') == 'empresa' and getattr(request.user, 'empresa', None):
        qs = qs.filter(empresa=request.user.empresa)
        empresas_list = [request.user.empresa]
        empresa_actual = request.user.empresa
    else:
        empresas_list = Empresa.objects.filter(activa=True).order_by('nombre')
        if empresa_id:
            qs = qs.filter(empresa_id=empresa_id)
            empresa_actual = Empresa.objects.filter(id=empresa_id).first()
        else:
            empresa_actual = None

    if faena:
        qs = qs.filter(faena_area__icontains=faena)
    if tipo_servicio:
        qs = qs.filter(tipo_servicio__icontains=tipo_servicio)
    if tipo_residuo:
        qs = qs.filter(tipo_residuo__icontains=tipo_residuo)
    if desde:
        qs = qs.filter(fecha__gte=desde)
    if hasta:
        qs = qs.filter(fecha__lte=hasta)

    tickets = list(qs)

    materiales_presentes_ids = DetalleMaterialTicket.objects.filter(ticket__in=qs).values_list('material_id', flat=True).distinct()
    if materiales_presentes_ids:
        materiales = list(CatalogoMaterialRetiro.objects.filter(id__in=materiales_presentes_ids).order_by('orden', 'nombre'))
    else:
        materiales = list(CatalogoMaterialRetiro.objects.filter(activo=True).order_by('orden', 'nombre'))

    filas = []
    totales_por_mat = {mat.id: Decimal('0.00') for mat in materiales}
    total_peso_bascula = Decimal('0.00')
    total_desglose_general = Decimal('0.00')
    total_unidades_general = Decimal('0.00')

    for t in tickets:
        total_peso_bascula += (t.peso_total_ticket or Decimal('0.00'))
        det_map = {d.material_id: d for d in t.detalles.all()}
        
        mat_cols = []
        total_desglose_ticket = Decimal('0.00')
        
        for mat in materiales:
            det = det_map.get(mat.id)
            if det:
                val_kg = det.peso_kg or Decimal('0.00')
                val_un = det.cantidad_unidades or Decimal('0.00')
                # Si el peso en kg es 0 pero hay unidades y factor, convertir a kg
                if val_kg == 0 and val_un > 0 and getattr(mat, 'peso_unitario_kg', 0) > 0:
                    val_kg = round(val_un * mat.peso_unitario_kg, 2)

                total_unidades_general += val_un
                total_desglose_general += val_kg
                total_desglose_ticket += val_kg
                totales_por_mat[mat.id] += val_kg

                mat_cols.append({
                    'material': mat,
                    'valor': val_kg,
                    'valor_kg': val_kg,
                    'valor_un': val_un,
                    'unidad': mat.unidad_medida,
                })
            else:
                mat_cols.append({
                    'material': mat,
                    'valor': Decimal('0.00'),
                    'valor_kg': Decimal('0.00'),
                    'valor_un': Decimal('0.00'),
                    'unidad': mat.unidad_medida,
                })

        filas.append({
            'ticket': t,
            'materiales_cols': mat_cols,
            'total_desglose_kg': total_desglose_ticket,
        })

    totales_fila = {
        'total_tickets': len(tickets),
        'peso_total_ticket': total_peso_bascula,
        'total_desglose_kg': total_desglose_general,
        'total_unidades': total_unidades_general,
        'materiales': [{'valor': totales_por_mat[mat.id]} for mat in materiales],
    }

    servicios_list = TicketRetiro.objects.values_list('tipo_servicio', flat=True).exclude(tipo_servicio__isnull=True).exclude(tipo_servicio='').distinct().order_by('tipo_servicio')

    context = {
        'filas': filas,
        'materiales': materiales,
        'totales_fila': totales_fila,
        'tickets_count': len(tickets),
        'columnas_materiales': materiales,
        'matriz_filas': filas,
        'total_peso_bascula': total_peso_bascula,
        'empresas': empresas_list,
        'empresas_list': empresas_list,
        'empresa_seleccionada': empresa_id,
        'empresa_actual': empresa_actual,
        'fecha_desde': desde,
        'fecha_hasta': hasta,
        'servicios_list': servicios_list,
        'filtros': {
            'empresa': empresa_id,
            'faena': faena,
            'tipo_servicio': tipo_servicio,
            'tipo_residuo': tipo_residuo,
            'desde': desde,
            'hasta': hasta,
        }
    }
    return render(request, 'servicios/retiros_informe.html', context)


@login_required
def exportar_retiros_excel(request):
    """
    Descarga del Informe Consolidado en Excel (.xlsx) con openpyxl.
    """
    empresa_id = request.GET.get('empresa', '').strip()
    faena = request.GET.get('faena', '').strip()
    tipo_servicio = request.GET.get('tipo_servicio', '').strip()
    tipo_residuo = request.GET.get('tipo_residuo', '').strip()
    desde = request.GET.get('desde', '').strip() or request.GET.get('fecha_desde', '').strip()
    hasta = request.GET.get('hasta', '').strip() or request.GET.get('fecha_hasta', '').strip()

    qs = TicketRetiro.objects.select_related('empresa').prefetch_related('detalles__material').all().order_by('fecha', 'id')

    empresa_nombre = "TODOS"
    if getattr(request.user, 'rol', '') == 'empresa' and getattr(request.user, 'empresa', None):
        qs = qs.filter(empresa=request.user.empresa)
        empresa_nombre = request.user.empresa.nombre
    elif empresa_id:
        qs = qs.filter(empresa_id=empresa_id)
        emp = Empresa.objects.filter(id=empresa_id).first()
        if emp:
            empresa_nombre = emp.nombre

    if faena:
        qs = qs.filter(faena_area__icontains=faena)
    if tipo_servicio:
        qs = qs.filter(tipo_servicio__icontains=tipo_servicio)
    if tipo_residuo:
        qs = qs.filter(tipo_residuo__icontains=tipo_residuo)
    if desde:
        qs = qs.filter(fecha__gte=desde)
    if hasta:
        qs = qs.filter(fecha__lte=hasta)

    tickets = list(qs)

    materiales_presentes_ids = DetalleMaterialTicket.objects.filter(ticket__in=qs).values_list('material_id', flat=True).distinct()
    columnas_materiales = list(CatalogoMaterialRetiro.objects.filter(id__in=materiales_presentes_ids).order_by('orden', 'nombre'))

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Consolidado Retiros"

    # Estilos Corporativos Redimir (#006BB8 y #95BF3C)
    font_title = Font(name="Calibri", size=14, bold=True, color="006BB8")
    font_sub = Font(name="Calibri", size=10, italic=True, color="475569")
    font_header = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    font_total = Font(name="Calibri", size=11, bold=True, color="000000")
    font_data = Font(name="Calibri", size=10)

    fill_header_main = PatternFill(start_color="006BB8", end_color="006BB8", fill_type="solid")
    fill_header_mat = PatternFill(start_color="95BF3C", end_color="95BF3C", fill_type="solid")
    fill_total = PatternFill(start_color="FEF08A", end_color="FEF08A", fill_type="solid")

    thin_border = Border(
        left=Side(style='thin', color='CBD5E1'),
        right=Side(style='thin', color='CBD5E1'),
        top=Side(style='thin', color='CBD5E1'),
        bottom=Side(style='thin', color='CBD5E1')
    )
    total_border = Border(
        top=Side(style='thin', color='000000'),
        bottom=Side(style='double', color='000000')
    )

    headers = ['N° FOLIO / TICKET', 'FECHA', 'EMPRESA / CLIENTE', 'TIPO SERVICIO', 'TIPO RESIDUO', 'PESO TOTAL BÁSCULA (kg)']
    
    col_mapping = []
    for mat in columnas_materiales:
        if mat.unidad_medida == 'kg_un':
            headers.append(f"{mat.nombre} (kg)")
            col_mapping.append((mat, 'peso'))
            headers.append(f"Cant. {mat.nombre} (un)")
            col_mapping.append((mat, 'cantidad'))
        elif mat.unidad_medida == 'un':
            headers.append(f"{mat.nombre} (un)")
            col_mapping.append((mat, 'cantidad'))
        else:
            headers.append(f"{mat.nombre} (kg)")
            col_mapping.append((mat, 'peso'))

    headers.append('OBSERVACIONES')
    headers.append('COMPROBANTE / RESPALDO')

    last_col_letter = get_column_letter(len(headers))
    ws.merge_cells(f'A1:{last_col_letter}1')
    ws['A1'] = "REDIMIR SPA — INFORME CONSOLIDADO DE RETIRO DE RESIDUOS"
    ws['A1'].font = font_title

    subtitulo_info = f"Empresa / Cliente: {empresa_nombre} | Faena: {faena or 'TODAS'} | Período: {desde or 'Inicio'} al {hasta or 'Cierre'}"
    ws.merge_cells(f'A2:{last_col_letter}2')
    ws['A2'] = subtitulo_info
    ws['A2'].font = font_sub

    ws.row_dimensions[1].height = 24
    ws.row_dimensions[2].height = 18
    ws.row_dimensions[4].height = 26

    start_row = 4
    for c_idx, h_text in enumerate(headers, 1):
        cell = ws.cell(start_row, c_idx, h_text)
        cell.font = font_header
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        if c_idx <= 6 or c_idx > 6 + len(col_mapping):
            cell.fill = fill_header_main
        else:
            cell.fill = fill_header_mat
        cell.border = thin_border

    curr_row = start_row + 1
    image_buffers = []

    for t in tickets:
        det_map = {d.material_id: d for d in t.detalles.all()}
        
        ws.cell(curr_row, 1, t.numero_ticket).alignment = Alignment(horizontal="center", vertical="center")
        ws.cell(curr_row, 2, t.fecha.strftime('%d/%m/%Y')).alignment = Alignment(horizontal="center", vertical="center")
        ws.cell(curr_row, 3, t.empresa.nombre).alignment = Alignment(vertical="center")
        ws.cell(curr_row, 4, t.tipo_servicio or '').alignment = Alignment(vertical="center")
        ws.cell(curr_row, 5, t.tipo_residuo or '').alignment = Alignment(vertical="center")
        
        c_peso = ws.cell(curr_row, 6, float(t.peso_total_ticket or 0))
        c_peso.number_format = '#,##0.0'
        c_peso.alignment = Alignment(horizontal="right", vertical="center")

        c_idx = 7
        for mat, metric in col_mapping:
            det = det_map.get(mat.id)
            val = None
            if det:
                if metric == 'peso':
                    val_kg = det.peso_kg
                    if (not val_kg or val_kg == 0) and det.cantidad_unidades and getattr(mat, 'peso_unitario_kg', 0) > 0:
                        val_kg = det.cantidad_unidades * mat.peso_unitario_kg
                    if val_kg and val_kg > 0:
                        val = float(val_kg)
                elif metric == 'cantidad' and det.cantidad_unidades and det.cantidad_unidades > 0:
                    val = float(det.cantidad_unidades)
            
            cell_m = ws.cell(curr_row, c_idx, val if val is not None else "")
            if val is not None:
                cell_m.number_format = '#,##0.0' if metric == 'peso' else '#,##0'
                cell_m.alignment = Alignment(horizontal="right", vertical="center")
            c_idx += 1

        c_obs = c_idx
        obs_val = t.observaciones or ""
        if t.operador_responsable:
            obs_val = f"Operador: {t.operador_responsable} — {obs_val}" if obs_val else f"Operador: {t.operador_responsable}"
        ws.cell(curr_row, c_obs, obs_val).alignment = Alignment(vertical="center", wrap_text=True)

        c_img = c_obs + 1
        cell_img = ws.cell(curr_row, c_img)
        cell_img.alignment = Alignment(horizontal="center", vertical="center")

        # ── Constantes para imagen anclada dentro de celda ──────────────────
        # EMU = English Metric Units: 914400 EMU = 1 pulgada = 96 px
        # 1 px = 9525 EMU  |  1 pt (fila) = 12700 EMU  |  1 char (col) ~= 66675 EMU
        PX_TO_EMU = 9525
        PT_TO_EMU = 12700
        IMG_MAX_W_PX = 180   # ancho maximo imagen en pixeles
        IMG_MAX_H_PX = 130   # alto maximo imagen en pixeles
        MARGEN_PX = 4        # margen interior de la celda en pixeles

        row_height = 24
        if t.respaldo_ticket:
            file_path = None
            try:
                file_path = t.respaldo_ticket.path
            except Exception:
                pass

            file_url = ""
            try:
                file_url = request.build_absolute_uri(t.respaldo_ticket.url)
            except Exception:
                file_url = getattr(t.respaldo_ticket, 'url', '')

            tiene_imagen = False
            if file_path and os.path.exists(file_path) and t.es_imagen_respaldo:
                try:
                    with PILImage.open(file_path) as pil_img:
                        pil_img = ImageOps.exif_transpose(pil_img)
                        orig_w, orig_h = pil_img.size
                        aspect = (orig_w / orig_h) if orig_h > 0 else 1.0

                        # Calcular dimensiones finales manteniendo aspecto
                        target_w = IMG_MAX_W_PX
                        target_h = int(target_w / aspect) if aspect > 0 else IMG_MAX_H_PX
                        if target_h > IMG_MAX_H_PX:
                            target_h = IMG_MAX_H_PX
                            target_w = int(target_h * aspect)

                        # Renderizar a 3x para nitidez
                        pil_img = pil_img.resize(
                            (target_w * 3, target_h * 3),
                            PILImage.Resampling.LANCZOS
                        )
                        buf = io.BytesIO()
                        if pil_img.mode in ('RGBA', 'LA'):
                            pil_img.save(buf, format='PNG')
                        else:
                            pil_img.convert('RGB').save(buf, format='JPEG', quality=90)
                        buf.seek(0)
                        image_buffers.append(buf)

                    img_obj = OpenpyxlImage(buf)
                    img_obj.width = target_w
                    img_obj.height = target_h

                    # ── Anclar imagen DENTRO de la celda con TwoCellAnchor ──
                    # Fila (0-indexed), col (0-indexed) en AnchorMarker
                    from openpyxl.drawing.spreadsheet_drawing import TwoCellAnchor, AnchorMarker
                    col0 = c_img - 1   # 0-indexed
                    row0 = curr_row - 1
                    margen_emu = MARGEN_PX * PX_TO_EMU
                    img_w_emu = target_w * PX_TO_EMU
                    img_h_emu = target_h * PX_TO_EMU

                    anchor = TwoCellAnchor(editAs='oneCell')
                    anchor._from = AnchorMarker(
                        col=col0, colOff=margen_emu,
                        row=row0, rowOff=margen_emu
                    )
                    anchor.to = AnchorMarker(
                        col=col0, colOff=img_w_emu + margen_emu,
                        row=row0, rowOff=img_h_emu + margen_emu
                    )
                    img_obj.anchor = anchor
                    ws._images.append(img_obj)

                    # Alto de fila exacto: imagen en pts (1px = 0.75pt) + margen
                    row_height = target_h * 0.75 + MARGEN_PX * 0.75 * 2
                    tiene_imagen = True
                except Exception as exc_img:
                    tiene_imagen = False

            if not tiene_imagen:
                # Sin imagen: texto clickeable con link
                if t.es_imagen_respaldo:
                    cell_img.value = "Ver Foto"
                elif t.respaldo_ticket.name.lower().endswith('.pdf'):
                    cell_img.value = "Ver PDF"
                else:
                    cell_img.value = "Ver Respaldo"
                if file_url:
                    cell_img.hyperlink = file_url
                    cell_img.font = Font(name="Calibri", size=9, color="0000FF", underline="single")

        ws.row_dimensions[curr_row].height = row_height

        for c in range(1, len(headers) + 1):
            cell = ws.cell(curr_row, c)
            if not cell.font or cell.font.color is None or cell.font.color.rgb != '0000FF':
                cell.font = font_data
            cell.border = thin_border

        curr_row += 1

    total_row = curr_row
    ws.merge_cells(start_row=total_row, start_column=1, end_row=total_row, end_column=5)
    cell_tot_lbl = ws.cell(total_row, 1, "TOTALES ACUMULADOS")
    cell_tot_lbl.font = font_total
    cell_tot_lbl.alignment = Alignment(horizontal="center", vertical="center")
    cell_tot_lbl.fill = fill_total

    col_letter_bascula = get_column_letter(6)
    if tickets:
        cell_tot_bascula = ws.cell(total_row, 6, f"=SUM({col_letter_bascula}{start_row + 1}:{col_letter_bascula}{total_row - 1})")
    else:
        cell_tot_bascula = ws.cell(total_row, 6, 0.0)
    cell_tot_bascula.font = font_total
    cell_tot_bascula.fill = fill_total
    cell_tot_bascula.number_format = '#,##0.0'
    cell_tot_bascula.border = total_border

    last_mat_col = 6 + len(col_mapping)
    for c_idx in range(7, last_mat_col + 1):
        c_letter = get_column_letter(c_idx)
        if tickets:
            cell_tot = ws.cell(total_row, c_idx, f"=SUM({c_letter}{start_row + 1}:{c_letter}{total_row - 1})")
        else:
            cell_tot = ws.cell(total_row, c_idx, 0.0)
        cell_tot.font = font_total
        cell_tot.fill = fill_total
        cell_tot.number_format = '#,##0.0'
        cell_tot.border = total_border

    for c_idx in range(last_mat_col + 1, len(headers) + 1):
        cell_empty = ws.cell(total_row, c_idx, "")
        cell_empty.fill = fill_total
        cell_empty.border = total_border

    for c in range(1, 6):
        ws.cell(total_row, c).border = total_border

    ws.row_dimensions[total_row].height = 24

    for col in ws.columns:
        col_letter = get_column_letter(col[0].column)
        max_len = 0
        for cell in col:
            val_str = str(cell.value or '')
            if cell.row in [1, 2]:
                continue
            max_len = max(max_len, len(val_str))
        ws.column_dimensions[col_letter].width = max(max_len + 4, 12)

    col_img_letter = get_column_letter(len(headers))
    # Ancho col imagen: IMG_MAX_W_PX=180 px / 7.5 px-por-char + margen
    ws.column_dimensions[col_img_letter].width = 26

    filename_empresa = re.sub(r'[^a-zA-Z0-9_-]', '_', empresa_nombre)
    timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M')
    filename = f"REDIMIR_Informe_Retiros_{filename_empresa}_{timestamp}.xlsx"

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    wb.save(response)
    return response


@login_required
def api_verificar_ticket_folio(request):
    """
    Verifica en tiempo real si un número de ticket de báscula ya existe en la base de datos.
    Permite notificar al usuario antes o durante el registro.
    """
    numero = request.GET.get('numero', '').strip()
    ticket_id = request.GET.get('ticket_id', '').strip()

    if not numero or len(numero) < 1:
        return JsonResponse({'existe': False})

    qs = TicketRetiro.objects.filter(numero_ticket__iexact=numero)
    if ticket_id and ticket_id.isdigit():
        qs = qs.exclude(pk=int(ticket_id))

    existente = qs.select_related('empresa').first()
    if existente:
        fecha_str = existente.fecha.strftime('%d/%m/%Y') if existente.fecha else 'fecha no indicada'
        empresa_nom = existente.empresa.nombre if existente.empresa else 'Empresa registrada'
        peso_str = f"{existente.peso_total_ticket} kg" if existente.peso_total_ticket is not None else ""
        return JsonResponse({
            'existe': True,
            'id': existente.id,
            'numero': existente.numero_ticket,
            'empresa': empresa_nom,
            'fecha': fecha_str,
            'peso': peso_str,
            'mensaje': f"El folio '{existente.numero_ticket}' ya fue registrado el {fecha_str} para {empresa_nom} ({peso_str})."
        })
    return JsonResponse({'existe': False})


@login_required
@require_POST
def api_leer_ticket_ia(request):
    """
    Recibe una foto o PDF de un ticket de pesaje/báscula y extrae sus datos con Gemini Vision.
    """
    archivo = request.FILES.get('archivo') or request.FILES.get('imagen')
    if not archivo:
        return JsonResponse({'ok': False, 'error': 'No se recibió ninguna imagen o PDF.'}, status=400)

    if archivo.size > 15 * 1024 * 1024:
        return JsonResponse({'ok': False, 'error': 'El archivo supera los 15 MB permitidos.'}, status=400)

    content_type = (getattr(archivo, 'content_type', '') or '').lower()
    nombre = (getattr(archivo, 'name', '') or '').lower()
    es_valido = (
        content_type.startswith('image/')
        or content_type == 'application/pdf'
        or nombre.endswith(('.jpg', '.jpeg', '.png', '.webp', '.heic', '.pdf'))
    )
    if not es_valido:
        return JsonResponse({'ok': False, 'error': 'Formato no soportado. Sube una foto (JPG/PNG) o PDF.'}, status=400)

    try:
        from .ai_ticket import leer_ticket_con_ia
        datos = leer_ticket_con_ia(archivo)
        return JsonResponse({'ok': True, 'datos': datos})
    except ValueError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    except Exception:
        return JsonResponse({'ok': False, 'error': 'Error inesperado al procesar el ticket con IA.'}, status=500)


@login_required
def api_materiales_retiro(request):
    materiales = CatalogoMaterialRetiro.objects.filter(activo=True).order_by('orden', 'nombre').values(
        'id', 'nombre', 'codigo', 'categoria', 'unidad_medida'
    )
    return JsonResponse({'materiales': list(materiales)})


@login_required
def galeria_fotos(request):
    """
    Galería consolidada de fotos y comprobantes con filtros por fecha, categoría y empresa.
    """
    empresa_id = request.GET.get('empresa', '').strip()
    categoria = request.GET.get('categoria', '').strip()
    desde = request.GET.get('desde', '').strip() or request.GET.get('fecha_desde', '').strip()
    hasta = request.GET.get('hasta', '').strip() or request.GET.get('fecha_hasta', '').strip()
    q = request.GET.get('q', '').strip()

    # Query base de tickets con respaldo
    tickets_qs = TicketRetiro.objects.select_related('empresa').exclude(respaldo_ticket='').exclude(respaldo_ticket__isnull=True).order_by('-fecha', '-id')

    if getattr(request.user, 'rol', '') == 'empresa' and getattr(request.user, 'empresa', None):
        tickets_qs = tickets_qs.filter(empresa=request.user.empresa)
        empresas_list = [request.user.empresa]
    else:
        empresas_list = Empresa.objects.filter(activa=True).order_by('nombre')
        if empresa_id:
            tickets_qs = tickets_qs.filter(empresa_id=empresa_id)

    if desde:
        tickets_qs = tickets_qs.filter(fecha__gte=desde)
    if hasta:
        tickets_qs = tickets_qs.filter(fecha__lte=hasta)
    if q:
        tickets_qs = tickets_qs.filter(
            Q(numero_ticket__icontains=q) |
            Q(faena_area__icontains=q) |
            Q(tipo_servicio__icontains=q) |
            Q(observaciones__icontains=q)
        )

    fotos = []
    categorias_encontradas = set()

    for t in tickets_qs:
        es_img = t.es_imagen_respaldo
        cat = t.tipo_servicio or 'Comprobante Báscula'
        categorias_encontradas.add(cat)

        if categoria and cat != categoria:
            continue

        fotos.append({
            'id': t.id,
            'url': t.respaldo_ticket.url if t.respaldo_ticket else '',
            'es_imagen': es_img,
            'numero_ticket': t.numero_ticket,
            'empresa': t.empresa.nombre,
            'empresa_id': t.empresa_id,
            'fecha': t.fecha,
            'faena': t.faena_area or 'Principal',
            'categoria': cat,
            'tipo_residuo': t.tipo_residuo,
            'peso_total': t.peso_total_ticket,
            'observaciones': t.observaciones,
            'tipo_fuente': 'Ticket Báscula',
            'detalle_url': f"/retiros/{t.id}/",
        })

    # Evidencias fotográficas de módulos si existen
    try:
        # Fotos RSD
        fotos_rsd_qs = FotoRegistroRSD.objects.select_related('registro__servicio__empresa').order_by('-fecha_subida')
        if getattr(request.user, 'rol', '') == 'empresa' and getattr(request.user, 'empresa', None):
            fotos_rsd_qs = fotos_rsd_qs.filter(registro__servicio__empresa=request.user.empresa)
        elif empresa_id:
            fotos_rsd_qs = fotos_rsd_qs.filter(registro__servicio__empresa_id=empresa_id)
        if desde:
            fotos_rsd_qs = fotos_rsd_qs.filter(registro__servicio__fecha_solicitud__date__gte=desde)
        if hasta:
            fotos_rsd_qs = fotos_rsd_qs.filter(registro__servicio__fecha_solicitud__date__lte=hasta)

        cat_rsd = 'Residuos Domiciliarios (RSD)'
        categorias_encontradas.add(cat_rsd)
        if not categoria or categoria == cat_rsd:
            for f in fotos_rsd_qs[:50]:
                srv = f.registro.servicio
                fotos.append({
                    'id': f"rsd_{f.id}",
                    'url': f.foto.url,
                    'es_imagen': True,
                    'numero_ticket': f"SRV #{srv.pk}",
                    'empresa': srv.empresa.nombre,
                    'empresa_id': srv.empresa_id,
                    'fecha': srv.fecha_solicitud.date(),
                    'faena': srv.direccion,
                    'categoria': cat_rsd,
                    'tipo_residuo': 'RSD / Basura',
                    'peso_total': f.registro.cantidad_kg,
                    'observaciones': f.registro.observaciones,
                    'tipo_fuente': 'Registro RSD',
                    'detalle_url': f"/servicios/{srv.pk}/",
                })
    except Exception:
        pass

    try:
        # Fotos Reciclables
        fotos_rec_qs = FotoRegistroReciclables.objects.select_related('registro__servicio__empresa').order_by('-fecha_subida')
        if getattr(request.user, 'rol', '') == 'empresa' and getattr(request.user, 'empresa', None):
            fotos_rec_qs = fotos_rec_qs.filter(registro__servicio__empresa=request.user.empresa)
        elif empresa_id:
            fotos_rec_qs = fotos_rec_qs.filter(registro__servicio__empresa_id=empresa_id)
        if desde:
            fotos_rec_qs = fotos_rec_qs.filter(registro__servicio__fecha_solicitud__date__gte=desde)
        if hasta:
            fotos_rec_qs = fotos_rec_qs.filter(registro__servicio__fecha_solicitud__date__lte=hasta)

        cat_rec = 'Puntos Verdes / Reciclables'
        categorias_encontradas.add(cat_rec)
        if not categoria or categoria == cat_rec:
            for f in fotos_rec_qs[:50]:
                srv = f.registro.servicio
                fotos.append({
                    'id': f"rec_{f.id}",
                    'url': f.foto.url,
                    'es_imagen': True,
                    'numero_ticket': f"SRV #{srv.pk}",
                    'empresa': srv.empresa.nombre,
                    'empresa_id': srv.empresa_id,
                    'fecha': srv.fecha_solicitud.date(),
                    'faena': srv.direccion,
                    'categoria': cat_rec,
                    'tipo_residuo': f.registro.get_material_display() if hasattr(f.registro, 'get_material_display') else 'Reciclable',
                    'peso_total': f.registro.cantidad_kg,
                    'observaciones': f.registro.observaciones,
                    'tipo_fuente': 'Registro Reciclaje',
                    'detalle_url': f"/servicios/{srv.pk}/",
                })
    except Exception:
        pass

    # Ordenar fotos cronológicamente descendente
    fotos.sort(key=lambda x: str(x['fecha']), reverse=True)

    paginator = Paginator(fotos, 32)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    context = {
        'page_obj': page_obj,
        'fotos': page_obj,
        'total_fotos': len(fotos),
        'empresas': empresas_list,
        'categorias': sorted(list(categorias_encontradas)),
        'filtros': {
            'empresa': empresa_id,
            'categoria': categoria,
            'desde': desde,
            'hasta': hasta,
            'q': q,
        }
    }
    return render(request, 'servicios/galeria.html', context)


@login_required
def migrar_lotes_a_tickets_view(request):
    """Acción rápida para administradores que sincroniza retiros de Lotes hacia Tickets."""
    if not _es_admin(request.user):
        messages.error(request, "Solo administradores pueden ejecutar esta sincronización.")
        return redirect('retiros-lista')

    from django.core.management import call_command
    from io import StringIO
    out = StringIO()
    call_command('migrar_lotes_a_tickets', stdout=out)
    messages.success(request, "✅ Se han sincronizado y migrado exitosamente todos los retiros desde Lotes de Recolección hacia el sistema de Tickets.")
    return redirect('retiros-lista')
