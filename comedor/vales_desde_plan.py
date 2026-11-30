"""Cierre de año 2026: los planes mensuales se cobran como vales diarios.

En diciembre quedan pocos días de clase, así que NO se emite el cargo mensual
(ver PERIODOS_SIN_CARGO_MENSUAL en comedor/cargos.py). En su lugar, a cada
alumno con plan mensual se le carga un vale diario por cada día de su plan que
cae dentro del rango de su nivel.

Reglas, día por día (solo días del plan del alumno):
1. Feriado / día sin comedor             -> no se carga.
2. Ya pasó                               -> no se carga.
3. Tiene inasistencia cargada            -> no se carga.
4. Ya tiene un vale diario ese día        -> no se carga (tampoco si lo canceló:
   así una segunda corrida no le vuelve a cargar lo que el padre canceló).
5. Tiene un almuerzo a favor sin usar    -> se usa (vale gratis), el más viejo
   primero, uno por día.
6. Si no                                 -> vale diario cobrado al precio fijo
   del nivel (sin descuento familiar).

Es idempotente: correrlo de nuevo no duplica nada. Se usa con el comando
`python manage.py vales_desde_plan` (vista previa) y `--aplicar`.
"""

from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from comedor.models import (
    CuentaComedor, Inasistencia, MovimientoComedor, ValeAFavor, ValeDiario,
    ValeMensual,
)
from comedor.cargos import _dias_semana_del_plan

DESDE = date(2026, 12, 1)
HASTA_POR_NIVEL = {
    'SECUNDARIA': date(2026, 12, 1),
    'PRIMARIA': date(2026, 12, 10),
    'JARDIN': date(2026, 12, 11),
}
PRECIO_POR_NIVEL = {
    'JARDIN': Decimal('10300.00'),
    'PRIMARIA': Decimal('14500.00'),
    'SECUNDARIA': Decimal('14500.00'),
}
# 07/12 día no laborable con fines turísticos, 08/12 feriado (Inmaculada
# Concepción). Además se excluye todo lo cargado en la tabla de Feriados.
DIAS_SIN_COMEDOR = {date(2026, 12, 7), date(2026, 12, 8)}

COBRAR = 'COBRAR'
A_FAVOR = 'A_FAVOR'
OMITIR = 'OMITIR'

MOTIVOS = {
    'feriado': 'feriado / sin comedor',
    'pasado': 'el día ya pasó',
    'inasistencia': 'tiene inasistencia cargada',
    'ya_tiene_vale': 'ya tiene vale diario ese día',
    'vale_cancelado': 'tenía un vale ese día y lo canceló',
}


def _dias_sin_comedor(desde, hasta, extra):
    from menu.models import Feriado
    feriados = set(
        Feriado.objects.filter(fecha__range=(desde, hasta)).values_list('fecha', flat=True)
    )
    return feriados | set(extra)


def _fechas(desde, hasta):
    d = desde
    while d <= hasta:
        yield d
        d += timedelta(days=1)


def planificar(desde=DESDE, hasta_por_nivel=None, precios=None,
               dias_sin_comedor=None, hoy=None):
    """Arma la lista de lo que se haría, sin tocar la base.

    Devuelve {'items': [...], 'sin_nivel': [clientes]}. Cada item es un dict
    {cliente, usuario, fecha, accion, motivo, monto, vale_a_favor, comentarios}.
    """
    hasta_por_nivel = hasta_por_nivel or HASTA_POR_NIVEL
    precios = precios or PRECIO_POR_NIVEL
    hoy = hoy or timezone.localdate()
    hasta_max = max(hasta_por_nivel.values())
    excluidos = _dias_sin_comedor(
        desde, hasta_max, DIAS_SIN_COMEDOR if dias_sin_comedor is None else dias_sin_comedor,
    )

    planes = (
        ValeMensual.objects
        .filter(cliente__usuario__is_active=True)
        .select_related('cliente__curso', 'cliente__usuario')
        .order_by('cliente__usuario__last_name', 'cliente__usuario__first_name',
                  'cliente__apellido', 'cliente__nombre')
    )

    items, sin_nivel = [], []
    for plan in planes:
        cliente = plan.cliente
        curso = getattr(cliente, 'curso', None)
        nivel = curso.nivel if curso else None
        if nivel not in hasta_por_nivel or nivel not in precios:
            sin_nivel.append(cliente)
            continue
        dias_plan = _dias_semana_del_plan(plan)
        fechas = [f for f in _fechas(desde, hasta_por_nivel[nivel])
                  if f.weekday() in dias_plan]
        if not fechas:
            continue

        inasistencias = set(
            Inasistencia.objects.filter(cliente=cliente, fecha__in=fechas)
            .values_list('fecha', flat=True)
        )
        vales = {}
        for v in ValeDiario.objects.filter(cliente=cliente, fecha__in=fechas):
            # Si hay uno vigente, manda ése; si solo hay cancelados, queda cancelado.
            if not v.cancelado or v.fecha not in vales:
                vales[v.fecha] = v
        a_favor = list(
            ValeAFavor.objects.filter(cliente=cliente, usado=False).order_by('creado', 'pk')
        )

        for fecha in fechas:
            item = {
                'cliente': cliente, 'usuario': cliente.usuario, 'fecha': fecha,
                'nivel': nivel, 'accion': OMITIR, 'motivo': None,
                'monto': Decimal('0.00'), 'vale_a_favor': None,
                'comentarios': (plan.comentarios or '')[:50],
            }
            if fecha in excluidos:
                item['motivo'] = 'feriado'
            elif fecha < hoy:
                item['motivo'] = 'pasado'
            elif fecha in inasistencias:
                item['motivo'] = 'inasistencia'
            elif fecha in vales:
                item['motivo'] = 'vale_cancelado' if vales[fecha].cancelado else 'ya_tiene_vale'
            elif a_favor:
                item['accion'] = A_FAVOR
                item['vale_a_favor'] = a_favor.pop(0)
            else:
                item['accion'] = COBRAR
                item['monto'] = precios[nivel]
            items.append(item)

    return {'items': items, 'sin_nivel': sin_nivel}


def _cobrar(item, registrado_por=None):
    cliente = item['cliente']
    vale = ValeDiario(
        usuario=cliente.usuario, cliente=cliente, fecha=item['fecha'],
        comentarios=item['comentarios'],
    )
    vale._skip_cargo = True  # se cobra acá, al precio fijo del cierre de año
    vale.save()
    cuenta = CuentaComedor.para(cliente.usuario)
    cuenta.agregar_movimiento(
        MovimientoComedor.CARGO_VALE_DIARIO, item['monto'],
        concepto=(f"Vale diario {item['fecha']:%d/%m/%Y} - "
                  f"{cliente.nombre} {cliente.apellido} (plan mensual)"),
        vale_diario=vale, cliente=cliente, registrado_por=registrado_por,
    )
    return vale


def aplicar(resultado, registrado_por=None):
    """Ejecuta lo planificado. Vuelve a chequear cada día antes de crear (por
    si cambió algo entre la vista previa y la aplicación). Devuelve contadores."""
    from comedor.inasistencias import usar_vale_a_favor

    cont = {'cobrados': 0, 'a_favor': 0, 'total': Decimal('0.00'), 'saltados': 0}
    for item in resultado['items']:
        if item['accion'] == OMITIR:
            continue
        cliente, fecha = item['cliente'], item['fecha']
        with transaction.atomic():
            if (ValeDiario.objects.filter(cliente=cliente, fecha=fecha).exists()
                    or Inasistencia.objects.filter(cliente=cliente, fecha=fecha).exists()):
                cont['saltados'] += 1
                continue
            if item['accion'] == A_FAVOR:
                vaf = ValeAFavor.objects.select_for_update().get(pk=item['vale_a_favor'].pk)
                if not vaf.usado:
                    usar_vale_a_favor(vaf, fecha, usuario=cliente.usuario)
                    cont['a_favor'] += 1
                    continue
                # El vale a favor ya se usó en el medio: se cobra.
                item = {**item, 'monto': PRECIO_POR_NIVEL[item['nivel']]}
            _cobrar(item, registrado_por=registrado_por)
            cont['cobrados'] += 1
            cont['total'] += item['monto']
    return cont
