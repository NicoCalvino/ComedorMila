from datetime import date, datetime, time
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase

from users.models import Perfil
from escuela.models import Colegio, Curso, Cliente
from menu.models import Feriado
from comedor.models import (
    CuentaComedor, Inasistencia, MovimientoComedor, Precio, ValeAFavor,
    ValeDiario, ValeMensual,
)
from comedor import vales_desde_plan as vdp
from comedor.cargos import generar_cargos_mensuales, desvios_del_periodo
from comedor.inasistencias import registrar_inasistencia_dia

HOY = date(2026, 11, 30)


class ValesDesdePlanTest(TestCase):
    def setUp(self):
        # 'hoy' fijo para que los tests no dependan de la fecha real.
        patcher = patch('django.utils.timezone.localdate', return_value=HOY)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.u = Perfil.objects.create_user(email="p@t.com", password="x", first_name="A", last_name="P")
        self.col = Colegio.objects.create(nombre="M")
        self.prim = Curso.objects.create(curso="1A", colegio=self.col, nivel="PRIMARIA")
        self.sec = Curso.objects.create(curso="1S", colegio=self.col, nivel="SECUNDARIA")
        self.jar = Curso.objects.create(curso="S5", colegio=self.col, nivel="JARDIN")

    def _alumno(self, curso, nombre="H", **dias):
        cli = Cliente.objects.create(usuario=self.u, nombre=nombre, apellido="P", curso=curso)
        ValeMensual.objects.create(usuario=self.u, cliente=cli, **dias)
        return cli

    def _plan(self):
        return vdp.planificar(hoy=HOY)

    def _fechas(self, res, cli, accion):
        return [i['fecha'] for i in res['items'] if i['cliente'] == cli and i['accion'] == accion]

    def _saldo(self):
        return CuentaComedor.para(self.u).saldo

    def test_rangos_por_nivel_y_feriados(self):
        todos = dict(lunes=True, martes=True, miercoles=True, jueves=True, viernes=True)
        p = self._alumno(self.prim, "Prim", **todos)
        s = self._alumno(self.sec, "Sec", **todos)
        j = self._alumno(self.jar, "Jar", **todos)
        res = self._plan()
        d = lambda n: date(2026, 12, n)
        self.assertEqual(self._fechas(res, s, vdp.COBRAR), [d(1)])
        self.assertEqual(self._fechas(res, p, vdp.COBRAR), [d(1), d(2), d(3), d(4), d(9), d(10)])
        self.assertEqual(self._fechas(res, j, vdp.COBRAR), [d(1), d(2), d(3), d(4), d(9), d(10), d(11)])

    def test_solo_dias_del_plan_y_precio_fijo(self):
        p = self._alumno(self.prim, lunes=True, miercoles=True)
        j = self._alumno(self.jar, "J", viernes=True)
        vdp.aplicar(self._plan())
        self.assertEqual(
            sorted(ValeDiario.objects.filter(cliente=p).values_list('fecha', flat=True)),
            [date(2026, 12, 2), date(2026, 12, 9)])
        self.assertEqual(
            list(ValeDiario.objects.filter(cliente=j).values_list('fecha', flat=True)),
            [date(2026, 12, 4), date(2026, 12, 11)])
        # 2 x 14500 + 2 x 10300, aunque haya precio de 1 día cargado (no se usa la fórmula)
        self.assertEqual(self._saldo(), Decimal("49600.00"))

    def test_no_usa_formula_de_precio(self):
        Precio.objects.create(colegio=self.col, alm_por_sem=1, nivel="PRIMARIA/SECUNDARIA",
                              nro_de_cliente=1, precio=Decimal("40000"))
        self._alumno(self.sec, lunes=False, martes=True)
        vdp.aplicar(self._plan())
        self.assertEqual(self._saldo(), Decimal("14500.00"))

    def test_inasistencia_cargada_no_se_cobra(self):
        p = self._alumno(self.prim, martes=True, miercoles=True)
        Inasistencia.objects.create(cliente=p, fecha=date(2026, 12, 2),
                                    resultado=Inasistencia.VALE_A_FAVOR)
        res = self._plan()
        self.assertEqual(self._fechas(res, p, vdp.COBRAR),
                         [date(2026, 12, 1), date(2026, 12, 9)])
        self.assertIn(date(2026, 12, 2), self._fechas(res, p, vdp.OMITIR))

    def test_usa_vale_a_favor_antes_de_cobrar(self):
        p = self._alumno(self.prim, martes=True, miercoles=True)
        a = ValeAFavor.objects.create(cliente=p)
        b = ValeAFavor.objects.create(cliente=p)
        cont = vdp.aplicar(self._plan())
        self.assertEqual(cont['a_favor'], 2)
        self.assertEqual(cont['cobrados'], 1)  # solo 9/12 (el 8 es feriado)
        a.refresh_from_db(); b.refresh_from_db()
        self.assertEqual((a.fecha_uso, b.fecha_uso), (date(2026, 12, 1), date(2026, 12, 2)))
        self.assertEqual(self._saldo(), Decimal("14500.00"))

    def test_vale_a_favor_de_un_hermano_no_se_usa(self):
        p = self._alumno(self.sec, "Uno", martes=True)
        h = self._alumno(self.prim, "Dos", lunes=True)
        ValeAFavor.objects.create(cliente=h)
        res = self._plan()
        self.assertEqual(self._fechas(res, p, vdp.COBRAR), [date(2026, 12, 1)])

    def test_idempotente_y_respeta_vales_existentes(self):
        p = self._alumno(self.prim, martes=True, miercoles=True)  # 1, 2 y 9/12
        ValeDiario.objects.create(usuario=self.u, cliente=p, fecha=date(2026, 12, 1))  # ya cargado (sin precio = $0)
        vdp.aplicar(self._plan())
        vdp.aplicar(self._plan())
        self.assertEqual(ValeDiario.objects.filter(cliente=p).count(), 3)
        self.assertEqual(self._saldo(), Decimal("29000.00"))  # solo 2 y 9/12

    def test_vale_cancelado_no_se_recarga(self):
        p = self._alumno(self.prim, martes=True, miercoles=True)
        vdp.aplicar(self._plan())
        self.assertEqual(self._saldo(), Decimal("43500.00"))
        v = ValeDiario.objects.get(cliente=p, fecha=date(2026, 12, 1))
        v.cancelado = True
        v.save()  # la señal devuelve
        vdp.aplicar(self._plan())
        self.assertFalse(ValeDiario.objects.filter(cliente=p, fecha=date(2026, 12, 1), cancelado=False).exists())
        self.assertEqual(self._saldo(), Decimal("29000.00"))

    def test_feriado_de_la_tabla_se_excluye(self):
        Feriado.objects.create(fecha=date(2026, 12, 3), nombre="X")
        p = self._alumno(self.prim, jueves=True)
        res = self._plan()
        self.assertEqual(self._fechas(res, p, vdp.COBRAR), [date(2026, 12, 10)])

    def test_usuario_inactivo_no(self):
        self._alumno(self.prim, martes=True)
        self.u.is_active = False
        self.u.save()
        self.assertEqual(self._plan()['items'], [])

    def test_vista_previa_no_toca_nada(self):
        self._alumno(self.prim, martes=True)
        self._plan()
        self.assertFalse(ValeDiario.objects.exists())
        self.assertFalse(MovimientoComedor.objects.exists())

    def test_diciembre_sin_cargo_mensual(self):
        Precio.objects.create(colegio=self.col, alm_por_sem=1, nivel="PRIMARIA/SECUNDARIA",
                              nro_de_cliente=1, precio=Decimal("40000"))
        self._alumno(self.prim, lunes=True)
        r = generar_cargos_mensuales(2026, 12)
        self.assertTrue(r.get('bloqueado'))
        self.assertFalse(MovimientoComedor.objects.filter(tipo=MovimientoComedor.CARGO_MENSUAL).exists())
        self.assertEqual(desvios_del_periodo(2026, 12)['desvios'], [])
        # Otros meses siguen igual
        self.assertEqual(len(generar_cargos_mensuales(2026, 11)['creados']), 1)


class InasistenciaSobreValeDiarioTest(TestCase):
    def setUp(self):
        # 'hoy' fijo para que los tests no dependan de la fecha real.
        patcher = patch('django.utils.timezone.localdate', return_value=HOY)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.u = Perfil.objects.create_user(email="q@t.com", password="x", first_name="A", last_name="P")
        col = Colegio.objects.create(nombre="M")
        cur = Curso.objects.create(curso="1A", colegio=col, nivel="PRIMARIA")
        self.cli = Cliente.objects.create(usuario=self.u, nombre="H", apellido="P", curso=cur)
        ValeMensual.objects.create(usuario=self.u, cliente=self.cli, martes=True, miercoles=True)
        self.antes9 = datetime.combine(HOY, time(8, 0))

    def _saldo(self):
        return CuentaComedor.para(self.u).saldo

    def test_devuelve_la_plata_del_vale(self):
        vdp.aplicar(vdp.planificar(hoy=HOY))
        self.assertEqual(self._saldo(), Decimal("43500.00"))  # 1, 2 y 9/12
        r = registrar_inasistencia_dia(self.cli, date(2026, 12, 2), ahora=self.antes9)
        self.assertEqual(r['resultado'], Inasistencia.DEVOLUCION)
        self.assertEqual(r['monto'], Decimal("14500.00"))
        self.assertEqual(self._saldo(), Decimal("29000.00"))
        self.assertTrue(ValeDiario.objects.get(cliente=self.cli, fecha=date(2026, 12, 2)).cancelado)
        self.assertFalse(ValeAFavor.objects.filter(cliente=self.cli).exists())  # no da almuerzo a favor además

    def test_vale_de_almuerzo_a_favor_vuelve_disponible(self):
        vaf = ValeAFavor.objects.create(cliente=self.cli)
        vdp.aplicar(vdp.planificar(hoy=HOY))
        registrar_inasistencia_dia(self.cli, date(2026, 12, 1), ahora=self.antes9)
        vaf.refresh_from_db()
        self.assertFalse(vaf.usado)
        self.assertEqual(self._saldo(), Decimal("29000.00"))  # 2 y 9/12 cobrados, nada devuelto

    def test_sin_vale_diario_sigue_igual(self):
        r = registrar_inasistencia_dia(self.cli, date(2026, 12, 2), ahora=self.antes9)
        self.assertEqual(r['resultado'], Inasistencia.VALE_A_FAVOR)
