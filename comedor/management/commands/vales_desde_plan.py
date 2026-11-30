"""Cierre de año: carga vales diarios a partir de los planes mensuales.

    python manage.py vales_desde_plan              # vista previa (no toca nada)
    python manage.py vales_desde_plan --csv x.csv  # vista previa + detalle en CSV
    python manage.py vales_desde_plan --aplicar    # ejecuta

Reglas y fechas en comedor/vales_desde_plan.py.
"""

import csv
from collections import OrderedDict
from decimal import Decimal

from django.core.management.base import BaseCommand

from comedor import vales_desde_plan as vdp


class Command(BaseCommand):
    help = "Carga vales diarios (cierre de año) según el plan mensual de cada alumno."

    def add_arguments(self, parser):
        parser.add_argument('--aplicar', action='store_true',
                            help="Ejecuta la carga. Sin esto solo muestra la vista previa.")
        parser.add_argument('--csv', help="Guarda el detalle día por día en este archivo CSV.")

    def handle(self, *args, **opts):
        res = vdp.planificar()
        items = res['items']

        familias = OrderedDict()
        for it in items:
            familias.setdefault(it['usuario'], []).append(it)

        self.stdout.write("Rangos: " + ", ".join(
            f"{n.title()} {vdp.DESDE:%d/%m}–{h:%d/%m}" for n, h in vdp.HASTA_POR_NIVEL.items()))
        self.stdout.write("Precios: " + ", ".join(
            f"{n.title()} ${p:,.0f}" for n, p in vdp.PRECIO_POR_NIVEL.items()))
        self.stdout.write("")

        for usuario, its in familias.items():
            total = sum((i['monto'] for i in its), Decimal('0'))
            self.stdout.write(f"== {usuario.first_name} {usuario.last_name} <{usuario.email}>  total ${total:,.2f}")
            por_hijo = OrderedDict()
            for i in its:
                por_hijo.setdefault(i['cliente'], []).append(i)
            for cliente, dias in por_hijo.items():
                partes = []
                for d in dias:
                    txt = f"{d['fecha']:%d/%m}"
                    if d['accion'] == vdp.A_FAVOR:
                        txt += " (a favor)"
                    elif d['accion'] == vdp.OMITIR:
                        txt += f" (no: {vdp.MOTIVOS[d['motivo']]})"
                    partes.append(txt)
                self.stdout.write(f"   {cliente.nombre} {cliente.apellido} [{dias[0]['nivel'].title()}]: " + ", ".join(partes))

        cobrar = [i for i in items if i['accion'] == vdp.COBRAR]
        a_favor = [i for i in items if i['accion'] == vdp.A_FAVOR]
        omitir = [i for i in items if i['accion'] == vdp.OMITIR]
        self.stdout.write("")
        self.stdout.write(f"Familias: {len(familias)}")
        self.stdout.write(f"Vales a cobrar: {len(cobrar)}  total ${sum((i['monto'] for i in cobrar), Decimal('0')):,.2f}")
        self.stdout.write(f"Vales con almuerzo a favor: {len(a_favor)}")
        resumen = {}
        for i in omitir:
            resumen[i['motivo']] = resumen.get(i['motivo'], 0) + 1
        for motivo, n in resumen.items():
            self.stdout.write(f"Días no cargados ({vdp.MOTIVOS[motivo]}): {n}")
        if res['sin_nivel']:
            self.stdout.write(self.style.WARNING(
                "Alumnos con plan pero sin curso/nivel reconocido (no se les carga nada): "
                + ", ".join(f"{c.nombre} {c.apellido}" for c in res['sin_nivel'])))

        if opts.get('csv'):
            with open(opts['csv'], 'w', newline='', encoding='utf-8-sig') as f:
                w = csv.writer(f, delimiter=';')
                w.writerow(['familia', 'email', 'alumno', 'nivel', 'fecha', 'accion', 'motivo', 'monto'])
                for i in items:
                    u, c = i['usuario'], i['cliente']
                    w.writerow([f"{u.first_name} {u.last_name}", u.email, f"{c.nombre} {c.apellido}",
                                i['nivel'], f"{i['fecha']:%d/%m/%Y}", i['accion'],
                                vdp.MOTIVOS.get(i['motivo'], ''), f"{i['monto']:.2f}"])
            self.stdout.write(f"Detalle guardado en {opts['csv']}")

        if not opts['aplicar']:
            self.stdout.write(self.style.NOTICE("\nVISTA PREVIA: no se cargó nada. Para ejecutar: --aplicar"))
            return

        cont = vdp.aplicar(res)
        self.stdout.write(self.style.SUCCESS(
            f"\nListo: {cont['cobrados']} vales cobrados (${cont['total']:,.2f}), "
            f"{cont['a_favor']} con almuerzo a favor, {cont['saltados']} saltados por cambios de último momento."))
