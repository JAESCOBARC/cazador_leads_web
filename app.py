#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Cazador Leads Web — API Flask
Expone la funcionalidad de búsqueda como servicio web
"""

import os
import csv
import gzip
import hashlib
import io
import json
import re
import secrets
import time
from collections import Counter

import requests
from datetime import date, timedelta
from functools import wraps

from flask import Flask, render_template, request, jsonify, session, redirect, url_for, Response
from pathlib import Path
from sqlalchemy import select, insert, update, func, and_, or_
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

import db
import escaner
import mensajes
import plantillas
import ajustes
import alertas
import correo
import radar
import redes
from cazador_leads import CazadorLeads

app = Flask(__name__, template_folder='templates', static_folder='static')
# Sin CORS: la interfaz se sirve desde este mismo origen.

app.config.update(
    SECRET_KEY=os.environ.get('SECRET_KEY') or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=bool(os.environ.get('RENDER')),
    PERMANENT_SESSION_LIFETIME=timedelta(days=14),
    MAX_CONTENT_LENGTH=1024 * 1024,   # tope de cualquier subida (la imagen de firma admite 300 KB)
)

BASE_DIR = Path(__file__).parent

db.init_db()

# ---------------------------------------------------------------- Rendimiento: compresión y caché de estáticos

_COMPRIMIBLES = ('text/', 'application/json', 'application/javascript', 'image/svg+xml')


@app.after_request
def optimizar_respuesta(resp):
    """gzip para texto (HTML, JSON, JS, CSS, CSV: se reduce entre 5 y 10 veces) y caché larga para los estáticos versionados."""
    if request.endpoint == 'static' and request.args.get('v') and resp.status_code == 200:
        resp.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    if (resp.status_code != 200 or 'Content-Encoding' in resp.headers or not resp.mimetype
            or not resp.mimetype.startswith(_COMPRIMIBLES) or 'gzip' not in request.headers.get('Accept-Encoding', '').lower()):
        return resp
    resp.direct_passthrough = False
    datos = resp.get_data()
    if len(datos) < 600:
        return resp
    resp.set_data(gzip.compress(datos, 5))
    resp.headers['Content-Encoding'] = 'gzip'
    resp.headers.add('Vary', 'Accept-Encoding')
    etag = resp.headers.get('ETag')
    if etag and not etag.startswith('W/'):
        resp.headers['ETag'] = 'W/' + etag
    return resp


@app.context_processor
def _estaticos():
    def asset(nombre):
        """URL de un estático con su fecha de modificación: se cachea un año y se renueva solo al cambiar el archivo."""
        try:
            v = int((BASE_DIR / 'static' / nombre).stat().st_mtime)
        except OSError:
            v = 0
        return url_for('static', filename=nombre, v=v)
    return {'asset': asset}


# ---------------------------------------------------------------- Autenticación

_intentos = {}  # ip -> (fallos, primer_fallo_ts)
MAX_FALLOS, VENTANA = 5, 600


# Caché corta de usuarios: evita una consulta a la base por cada petición (en Postgres remoto son varios ms cada vez).
# Solo se guardan usuarios activos y se vacía al crear o editar usuarios, así que desactivar a alguien surte efecto ya.
_USUARIOS = {}      # uid -> (momento, usuario)
_NOMBRES = {'t': 0.0, 'd': None}
USUARIOS_TTL = 10


def invalidar_usuarios():
    _USUARIOS.clear()
    _NOMBRES.update(t=0.0, d=None)


def usuario_actual():
    uid = session.get('uid')
    if not uid:
        return None
    hit = _USUARIOS.get(uid)
    if hit and time.time() - hit[0] < USUARIOS_TTL:
        return dict(hit[1])
    with db.engine.connect() as conn:
        row = conn.execute(select(db.usuarios).where(
            db.usuarios.c.id == uid, db.usuarios.c.activo.is_(True))).mappings().first()
    if not row:
        _USUARIOS.pop(uid, None)
        return None
    user = dict(row)
    _USUARIOS[uid] = (time.time(), user)
    return dict(user)


@app.before_request
def exigir_login():
    if request.endpoint in ('login', 'static') or request.endpoint is None:
        return None
    user = usuario_actual()
    if user is None:
        session.clear()
        if request.path.startswith('/api/'):
            return jsonify({'error': 'Sesión no iniciada'}), 401
        return redirect(url_for('login'))
    request.user = user
    # Anti-CSRF: las peticiones que modifican datos deben llevar una cabecera propia
    # (un sitio externo no puede enviarla sin permiso CORS, y aquí no hay CORS).
    if (request.method in ('POST', 'PATCH', 'PUT', 'DELETE') and request.path.startswith('/api/')
            and request.headers.get('X-Requested-With') != 'fetch'):
        return jsonify({'error': 'Petición no permitida'}), 403
    return None


def solo_admin(fn):
    @wraps(fn)
    def inner(*a, **kw):
        if request.user['rol'] != 'admin':
            return jsonify({'error': 'Solo administradores'}), 403
        return fn(*a, **kw)
    return inner


@app.route('/login', methods=['GET', 'POST'])
def login():
    error = None
    if request.method == 'POST':
        ip = request.remote_addr or '?'
        fallos, desde = _intentos.get(ip, (0, time.time()))
        if time.time() - desde > VENTANA:
            fallos, desde = 0, time.time()
        if fallos >= MAX_FALLOS:
            error = 'Demasiados intentos. Espera unos minutos.'
        else:
            nombre = (request.form.get('usuario') or '').strip().lower()
            with db.engine.connect() as conn:
                row = conn.execute(select(db.usuarios).where(
                    db.usuarios.c.usuario == nombre, db.usuarios.c.activo.is_(True))).mappings().first()
            if row and check_password_hash(row['password_hash'], request.form.get('password') or ''):
                _intentos.pop(ip, None)
                session.clear()
                session['uid'] = row['id']
                session.permanent = True
                return redirect(url_for('index'))
            _intentos[ip] = (fallos + 1, desde)
            error = 'Usuario o contraseña incorrectos'
    return render_template('login.html', error=error)


@app.route('/logout', methods=['POST'])
def logout():
    session.clear()
    return redirect(url_for('login'))


@app.route('/')
def index():
    """Sirve la página principal"""
    return render_template('index.html')


@app.route('/api/yo')
def yo():
    u = request.user
    return jsonify({'id': u['id'], 'usuario': u['usuario'], 'nombre': u['nombre'], 'rol': u['rol']})


@app.route('/api/sectores')
def sectores():
    return jsonify({'sectores': escaner.SECTORES, 'coberturas': {
        k: {'puntos': p, 'paginas': g, 'creditos_por_sector': p * g} for k, (p, g) in radar.COBERTURAS.items()}})


@app.route('/api/geocodificar')
def geocodificar():
    """Resuelve ciudad+país a coordenadas (para mover el mapa). Usa la misma caché que el radar."""
    ciudad = (request.args.get('ciudad') or '').strip()
    pais = (request.args.get('pais') or '').strip()
    if not ciudad or not pais:
        return jsonify({'error': 'Ciudad y país son requeridos'}), 400
    try:
        geo = CazadorLeads().geocodificar(ciudad, pais)
    except Exception as e:  # noqa: BLE001
        return jsonify({'error': f'No se pudo ubicar: {e}'}), 502
    if not geo:
        return jsonify({'error': 'Ubicación no encontrada'}), 404
    return jsonify({'lat': geo['lat'], 'lon': geo['lon'], 'nombre': geo['display_name']})


@app.route('/api/radar', methods=['POST'])
def lanzar_radar():
    """Lanza una exploración en segundo plano y devuelve el id para consultar el progreso."""
    d = request.get_json(silent=True) or {}
    ciudad = (d.get('ciudad') or '').strip()
    pais = (d.get('pais') or '').strip()
    sectores_ = [str(x).strip() for x in (d.get('sectores') or []) if str(x).strip()]
    sectores_ = list(dict.fromkeys(sectores_))[:radar.MAX_SECTORES]
    cobertura = d.get('cobertura') if d.get('cobertura') in radar.COBERTURAS else 'normal'
    if not ciudad or not pais or not sectores_:
        return jsonify({'error': 'Ciudad, país y al menos un sector son requeridos'}), 400
    job_id = radar.iniciar(ciudad, pais, sectores_, cobertura, bool(d.get('analizar_webs', True)),
                           request.user['id'])
    return jsonify({'job_id': job_id, 'creditos_estimados': radar.creditos_estimados(len(sectores_), cobertura)}), 202


@app.route('/api/radar/<job_id>')
def estado_radar(job_id):
    job = radar.estado(job_id)
    if not job or job['user_id'] != request.user['id'] or job.get('tipo') == 'redes':
        return jsonify({'error': 'Exploración no encontrada'}), 404
    out = {'estado': job['estado'], 'etapa': job['etapa'], 'progreso': job['progreso'], 'error': job['error']}
    if job['estado'] == 'listo':
        res = dict(job['resultado'])
        ids = res.pop('lead_ids')
        if ids:
            with db.engine.connect() as conn:
                nombres = _nombres_usuarios(conn)
                rows = conn.execute(select(db.leads).where(db.leads.c.id.in_(ids))).mappings().all()
            por_id = {r['id']: _lead_dict(r, nombres) for r in rows}
            res['leads'] = sorted((por_id[i] for i in ids if i in por_id), key=lambda l: -(l['score'] or 0))
        else:
            res['leads'] = []
        out['resultado'] = res
    return jsonify(out)


# ---------------------------------------------------------------- Leads

def _iso(dt):
    return dt.isoformat() if dt else None


def _lead_dict(r, nombres):
    return {
        'id': r['id'], 'nombre': r['nombre'], 'telefono': r['telefono'] or '', 'email': r['email'] or '',
        'whatsapp': r['whatsapp'] or '', 'redes_sociales': r['redes_sociales'] or '',
        'direccion': r['direccion'] or '', 'nicho': r['nicho'] or '', 'ciudad': r['ciudad'] or '',
        'pais': r['pais'] or '', 'canal_recomendado': r['canal_recomendado'],
        'asunto': r.get('asunto') or '', 'cuerpo': r.get('cuerpo') or '', 'estado': r['estado'],
        'canal_contacto': r['canal_contacto'], 'asignado_a': r['asignado_a'],
        'asignado_nombre': nombres.get(r['asignado_a']), 'contactado_en': _iso(r['contactado_en']),
        'proximo_seguimiento': _iso(r['proximo_seguimiento']), 'notas': r.get('notas') or '',
        'creado_en': _iso(r['creado_en']),
        'rating': r['rating'], 'resenas': r['resenas'], 'tipo': r['tipo'] or '', 'lat': r['lat'], 'lon': r['lon'],
        'web_url': r['web_url'] or '', 'tiene_web': r['tiene_web'], 'maps_url': r['maps_url'] or '',
        'score': r['score'] or 0, 'prioridad': r['prioridad'], 'ticket': r['ticket'],
        'competidores': r['competidores'], 'plantilla': r['plantilla'],
        'oportunidades': _json(r['oportunidades'], []), 'diagnostico': _json(r.get('diagnostico'), {}),
        'escaneado_en': _iso(r['escaneado_en']),
    }


def _json(v, defecto):
    try:
        return json.loads(v) if v else defecto
    except ValueError:
        return defecto


def _nombres_usuarios(conn):
    if _NOMBRES['d'] is not None and time.time() - _NOMBRES['t'] < USUARIOS_TTL:
        return _NOMBRES['d']
    d = {u.id: u.nombre for u in conn.execute(select(db.usuarios.c.id, db.usuarios.c.nombre))}
    _NOMBRES.update(t=time.time(), d=d)
    return d


@app.route('/api/leads')
def listar_leads():
    L = db.leads
    cond = []
    estado = request.args.get('estado')
    if estado in db.ESTADOS:
        cond.append(L.c.estado == estado)
    asignado = request.args.get('asignado')
    if asignado == 'ninguno':
        cond.append(L.c.asignado_a.is_(None))
    elif asignado and asignado.isdigit():
        cond.append(L.c.asignado_a == int(asignado))
    if request.args.get('seguimiento') == 'pendiente':
        cond.append(and_(L.c.proximo_seguimiento.isnot(None), L.c.proximo_seguimiento <= date.today(),
                         L.c.estado.in_(['contactado', 'respondio'])))
    prioridad = request.args.get('prioridad')
    if prioridad in db.PRIORIDADES:
        cond.append(L.c.prioridad == prioridad)
    opp = request.args.get('oportunidad')
    if opp in escaner.OPORTUNIDADES:
        cond.append(L.c.oportunidades.like('%"tipo": "' + opp + '"%'))
    q = (request.args.get('q') or '').strip().lower()
    if q:
        like = f'%{q}%'
        cond.append(or_(func.lower(L.c.nombre).like(like), func.lower(L.c.telefono).like(like),
                        func.lower(L.c.nicho).like(like), func.lower(L.c.ciudad).like(like)))
    # La lista no necesita el diagnóstico completo, el mensaje ni las notas (pesan mucho): se piden al abrir el lead.
    pesadas = {'diagnostico', 'cuerpo', 'asunto', 'notas'}
    columnas = [c for c in L.c if c.name not in pesadas]
    with db.engine.connect() as conn:
        nombres = _nombres_usuarios(conn)
        rows = conn.execute(select(*columnas).where(*cond).order_by(func.coalesce(L.c.score, 0).desc(), L.c.creado_en.desc(), L.c.id.desc())
                            .limit(500)).mappings().all()
    return jsonify({'leads': [_lead_dict(r, nombres) for r in rows]})


@app.route('/api/leads/<int:lead_id>', methods=['GET'])
def detalle_lead(lead_id):
    with db.engine.connect() as conn:
        nombres = _nombres_usuarios(conn)
        r = conn.execute(select(db.leads).where(db.leads.c.id == lead_id)).mappings().first()
        if not r:
            return jsonify({'error': 'Lead no encontrado'}), 404
        hist = conn.execute(select(db.contactos).where(db.contactos.c.lead_id == lead_id)
                            .order_by(db.contactos.c.fecha.desc(), db.contactos.c.id.desc())).mappings().all()
        correos = conn.execute(select(db.envios).where(db.envios.c.lead_id == lead_id)
                               .order_by(db.envios.c.fecha.desc(), db.envios.c.id.desc())).mappings().all()
    d = _lead_dict(r, nombres)
    d['correos'] = [{'estado': e['estado'], 'asunto': e['asunto'] or '', 'destino': e['destino'], 'cuerpo': e['cuerpo'] or '',
                     'error': e['error'] or '', 'usuario': nombres.get(e['usuario_id'], '—'), 'fecha': _iso(e['fecha'])} for e in correos]
    d['historial'] = [{'estado': h['estado'], 'canal': h['canal'], 'nota': h['nota'] or '',
                       'usuario': nombres.get(h['usuario_id'], '—'), 'fecha': _iso(h['fecha'])} for h in hist]
    return jsonify(d)


@app.route('/api/leads/<int:lead_id>', methods=['PATCH'])
def actualizar_lead(lead_id):
    """Cambia estado / asignación / seguimiento / notas y registra el contacto.
    Al pasar de 'nuevo' a cualquier otro estado, el lead queda asignado a un usuario
    (el indicado en `asignado_a` o, si no se indica, el usuario que lo marca)."""
    data = request.get_json(silent=True) or {}
    L = db.leads
    with db.engine.begin() as conn:
        lead = conn.execute(select(L).where(L.c.id == lead_id)).mappings().first()
        if not lead:
            return jsonify({'error': 'Lead no encontrado'}), 404

        cambios = {}
        estado = data.get('estado', lead['estado'])
        if estado not in db.ESTADOS:
            return jsonify({'error': 'Estado no válido'}), 400

        canal = data.get('canal_contacto', lead['canal_contacto'])
        if canal not in (None, '') and canal not in db.CANALES:
            return jsonify({'error': 'Canal no válido'}), 400

        asignado = lead['asignado_a']
        if 'asignado_a' in data:
            asignado = data['asignado_a']
            if asignado in ('', None):
                asignado = None
            else:
                try:
                    asignado = int(asignado)
                except (TypeError, ValueError):
                    return jsonify({'error': 'Usuario asignado no válido'}), 400
                ok = conn.execute(select(db.usuarios.c.id).where(
                    db.usuarios.c.id == asignado, db.usuarios.c.activo.is_(True))).first()
                if not ok:
                    return jsonify({'error': 'El usuario asignado no existe o está inactivo'}), 400
        if estado != 'nuevo' and asignado is None:
            asignado = request.user['id']

        if 'proximo_seguimiento' in data:
            v = data['proximo_seguimiento']
            try:
                cambios['proximo_seguimiento'] = date.fromisoformat(v) if v else None
            except (TypeError, ValueError):
                return jsonify({'error': 'Fecha de seguimiento no válida'}), 400
        if 'notas' in data:
            cambios['notas'] = (data['notas'] or '')[:5000]

        cambio_estado = estado != lead['estado']
        if (cambio_estado and estado == 'contactado' and 'proximo_seguimiento' not in data
                and not lead['proximo_seguimiento']):
            cambios['proximo_seguimiento'] = date.today() + timedelta(days=mensajes.PASOS_DIAS[0])
        cambios.update(estado=estado, asignado_a=asignado, canal_contacto=canal or None,
                       actualizado_en=db.ahora())
        if cambio_estado and estado != 'nuevo' and not lead['contactado_en']:
            cambios['contactado_en'] = db.ahora()

        conn.execute(update(L).where(L.c.id == lead_id).values(**cambios))
        if cambio_estado:
            conn.execute(insert(db.contactos).values(
                lead_id=lead_id, usuario_id=request.user['id'], estado=estado, canal=canal or None,
                nota=(data.get('nota') or '')[:2000], fecha=db.ahora(),
                plantilla=(data.get('plantilla') or '')[:60] or None))
    return detalle_lead(lead_id)


@app.route('/api/leads/<int:lead_id>/mensaje')
def mensaje_lead(lead_id):
    """Mensaje para el ángulo/canal/paso pedidos (por defecto: principal, canal real y paso según
    los contactos ya registrados)."""
    with db.engine.connect() as conn:
        r = conn.execute(select(db.leads).where(db.leads.c.id == lead_id)).mappings().first()
        if not r:
            return jsonify({'error': 'Lead no encontrado'}), 404
        enviados = conn.execute(select(func.count()).select_from(db.contactos).where(
            db.contactos.c.lead_id == lead_id, db.contactos.c.estado == 'contactado')).scalar()
    paso = request.args.get('paso')
    paso = int(paso) if paso and paso.isdigit() else min(enviados, 2)
    lead = radar.lead_desde_fila(r)
    m = mensajes.construir(lead, angulo=request.args.get('angulo'), canal=request.args.get('canal'),
                           paso=min(paso, 2), variante=request.args.get('variante'))
    m['toques'] = enviados
    return jsonify(m)


def _aplicar_toque(lead_id, user_id, canal, plantilla=None, nota=None):
    """Registra un contacto y agenda el siguiente según la secuencia (día +3, luego +4).
    Devuelve None si todo va bien, o (mensaje, código http)."""
    L = db.leads
    with db.engine.begin() as conn:
        lead = conn.execute(select(L).where(L.c.id == lead_id)).mappings().first()
        if not lead:
            return 'Lead no encontrado', 404
        if lead['estado'] in ('cerrado', 'descartado'):
            return 'Este lead ya está cerrado o descartado', 400
        previos = conn.execute(select(func.count()).select_from(db.contactos).where(
            db.contactos.c.lead_id == lead_id, db.contactos.c.estado == 'contactado')).scalar()
        estado = lead['estado'] if lead['estado'] != 'nuevo' else 'contactado'
        dias = mensajes.PASOS_DIAS.get(previos)
        cambios = dict(estado=estado, canal_contacto=canal, actualizado_en=db.ahora(),
                       asignado_a=lead['asignado_a'] or user_id,
                       proximo_seguimiento=date.today() + timedelta(days=dias) if dias else None)
        if not lead['contactado_en']:
            cambios['contactado_en'] = db.ahora()
        conn.execute(update(L).where(L.c.id == lead_id).values(**cambios))
        conn.execute(insert(db.contactos).values(
            lead_id=lead_id, usuario_id=user_id, estado='contactado', canal=canal,
            nota=(nota or '')[:2000], fecha=db.ahora(), plantilla=(plantilla or '')[:60] or None))
    return None


@app.route('/api/leads/<int:lead_id>/toque', methods=['POST'])
def registrar_toque(lead_id):
    """Registra un nuevo contacto (mensaje inicial o seguimiento) y agenda el siguiente
    según la secuencia: día +3 tras el primero, +4 tras el seguimiento, luego nada."""
    d = request.get_json(silent=True) or {}
    canal = d.get('canal')
    if canal not in db.CANALES:
        return jsonify({'error': 'Canal no válido'}), 400
    err = _aplicar_toque(lead_id, request.user['id'], canal, d.get('plantilla'), d.get('nota'))
    if err:
        return jsonify({'error': err[0]}), err[1]
    return detalle_lead(lead_id)


# ---------------------------------------------------------------- Envío de propuestas por email
# Siempre manual (CLAUDE.md): un lead a la vez, con vista previa y confirmación, solo al email que el propio
# negocio publicó, con límite diario, línea de baja y registro en el historial.

ENVIO_MAX_DIA = max(1, int(os.environ.get('ENVIO_MAX_DIA', '5') or 5))  # valor inicial; lo guardado en Ajustes tiene prioridad


def _envio_max():
    v = ajustes.obtener_entero('ENVIO_MAX_DIA')
    return max(1, v) if v else ENVIO_MAX_DIA


def _inicio_del_dia():
    return db.ahora().replace(hour=0, minute=0, second=0, microsecond=0)


def _enviados_hoy(conn=None):
    q = select(func.count()).select_from(db.envios).where(db.envios.c.estado == 'enviado', db.envios.c.fecha >= _inicio_del_dia())
    if conn is not None:
        return conn.execute(q).scalar()
    with db.engine.connect() as c:
        return c.execute(q).scalar()


def _baja_envio():
    return ('Te escribo porque encontré tu negocio en Google Maps. Si no quieres recibir más mensajes, '
            'responde «no» y no volveré a escribirte.')


def _pie_envio():
    firma = ' · '.join(x for x in (ajustes.obtener('REMITENTE_NOMBRE').strip(), ajustes.obtener('AGENCIA_NOMBRE').strip()) if x)
    return '\n\n--\n' + (firma + '\n' if firma else '') + _baja_envio()


def _enviar_propuesta(asunto, cuerpo, destinos, aviso=None):
    """Envía el mensaje con su firma de texto y la línea de baja. Si hay imagen de firma, el correo sale también
    en HTML con la imagen incrustada; el texto plano va siempre como alternativa."""
    texto = (aviso + '\n\n' if aviso else '') + cuerpo + _pie_envio()
    reply_to = ajustes.obtener('EMAIL_RESPONDER_A').strip() or None
    img = plantillas.imagen()
    if not img:
        return correo.enviar(asunto, texto, destinos=destinos, reply_to=reply_to)
    cid = 'firma-' + secrets.token_hex(8) + '@cazadorleads'
    html = correo.html_propuesta(cuerpo, _baja_envio(), {'cid': cid, 'ancho': img['ancho'], 'alt': ajustes.obtener('AGENCIA_NOMBRE').strip() or 'Firma'}, aviso,
                                 [u for u in plantillas.cta_enlaces().values() if u])
    return correo.enviar(asunto, texto, html, destinos=destinos, reply_to=reply_to,
                         imagenes=[{'cid': cid, 'datos': bytes(img['contenido']), 'tipo': img['tipo'], 'nombre': 'firma'}])


_ULTIMA_PRUEBA = {}


@app.route('/api/leads/<int:lead_id>/enviar-prueba', methods=['POST'])
def enviar_prueba_lead(lead_id):
    """Manda el mensaje tal como lo vería el cliente, pero SOLO a tus propios destinatarios de avisos (nunca al lead).
    No cuenta en el tope diario, no se registra como envío al cliente y no cambia el estado del lead."""
    d = request.get_json(silent=True) or {}
    asunto = re.sub(r'\s+', ' ', str(d.get('asunto') or '')).strip()
    cuerpo = str(d.get('cuerpo') or '').strip()
    if not 3 <= len(asunto) <= 190 or not 20 <= len(cuerpo) <= 5000:
        return jsonify({'error': 'El asunto o el mensaje no tienen una longitud válida'}), 400
    if not correo.proveedor():
        return jsonify({'error': 'El envío de correo no está configurado: ve a Ajustes → Correo'}), 400
    destinos = correo.destinatarios()
    if not destinos:
        return jsonify({'error': 'Pon tu email en Ajustes → Correo → destinatarios de los avisos para recibir las pruebas'}), 400
    with db.engine.connect() as conn:
        if not conn.execute(select(db.leads.c.id).where(db.leads.c.id == lead_id)).first():
            return jsonify({'error': 'Lead no encontrado'}), 404
    ahora = time.time()
    uid = request.user['id']
    if ahora - _ULTIMA_PRUEBA.get(uid, 0) < 10:
        return jsonify({'error': 'Espera unos segundos entre pruebas'}), 429
    _ULTIMA_PRUEBA[uid] = ahora
    pendientes = sorted(set(re.findall(r'\[TU [^\]]*\]', asunto + cuerpo)))
    aviso_prueba = ('[PRUEBA — no se envió al cliente. Así se vería su correo.]\n\n')
    try:
        _enviar_propuesta('[PRUEBA] ' + asunto, cuerpo, destinos, aviso=aviso_prueba.strip())
    except correo.CorreoError as e:
        return jsonify({'error': str(e)}), 502
    return jsonify({'ok': True, 'destinos': [correo.enmascarar(x) for x in destinos], 'pendientes': pendientes})


@app.route('/api/leads/<int:lead_id>/enviar-email', methods=['POST'])
def enviar_email_lead(lead_id):
    d = request.get_json(silent=True) or {}
    if d.get('confirmar') is not True:
        return jsonify({'error': 'Confirma el envío tras revisar el mensaje'}), 400
    asunto = re.sub(r'\s+', ' ', str(d.get('asunto') or '')).strip()
    cuerpo = str(d.get('cuerpo') or '').strip()
    if not 3 <= len(asunto) <= 200:
        return jsonify({'error': 'El asunto debe tener entre 3 y 200 caracteres'}), 400
    if not 20 <= len(cuerpo) <= 5000:
        return jsonify({'error': 'El mensaje debe tener entre 20 y 5000 caracteres'}), 400
    if re.search(r'\[TU [^\]]*\]', asunto + cuerpo):
        return jsonify({'error': 'El mensaje aún tiene datos por completar ([TU NOMBRE], [TU CARGO], [TU AGENCIA]…). '
                                 'Complétalos en Ajustes → Remitente y firma.'}), 400
    if not correo.proveedor():
        return jsonify({'error': 'El envío de correo no está configurado: ve a Ajustes → Correo'}), 400
    L, E = db.leads, db.envios
    with db.engine.connect() as conn:
        r = conn.execute(select(L).where(L.c.id == lead_id)).mappings().first()
        if not r:
            return jsonify({'error': 'Lead no encontrado'}), 404
        if r['estado'] in ('cerrado', 'descartado'):
            return jsonify({'error': 'Este lead ya está cerrado o descartado'}), 400
        destino = (r['email'] or '').strip()
        if not correo._EMAIL.match(destino):
            return jsonify({'error': 'Este lead no tiene un email publicado. Búscalo en su web o en sus redes'}), 400
        if _enviados_hoy(conn) >= _envio_max():
            return jsonify({'error': f'Límite diario alcanzado ({_envio_max()} correos). Se recomienda no enviar en masa'}), 429
        reciente = conn.execute(select(func.count()).select_from(E).where(
            E.c.lead_id == lead_id, E.c.estado == 'enviado', E.c.fecha >= db.ahora() - timedelta(hours=24))).scalar()
        if reciente:
            return jsonify({'error': 'Ya enviaste un correo a este lead en las últimas 24 horas'}), 409
    try:
        _enviar_propuesta(asunto, cuerpo, [destino])
    except correo.CorreoError as e:
        with db.engine.begin() as conn:
            conn.execute(insert(E).values(lead_id=lead_id, usuario_id=request.user['id'], destino=destino, asunto=asunto[:255],
                                          estado='error', error=str(e)[:250], cuerpo=cuerpo, fecha=db.ahora()))
        return jsonify({'error': str(e)}), 502
    with db.engine.begin() as conn:
        conn.execute(insert(E).values(lead_id=lead_id, usuario_id=request.user['id'], destino=destino, asunto=asunto[:255],
                                      estado='enviado', cuerpo=cuerpo, fecha=db.ahora()))
    _aplicar_toque(lead_id, request.user['id'], 'email', d.get('plantilla'), f'Correo enviado: {asunto}')
    out = detalle_lead(lead_id).get_json()
    out['envios_restantes_hoy'] = max(0, _envio_max() - _enviados_hoy())
    return jsonify(out)


# ---------------------------------------------------------------- Módulo Contacto (textos de los mensajes + imagen de firma)

def _estado_contacto():
    return {
        'angulos': [{'id': a, 'titulo': escaner.OPORTUNIDADES[a]['titulo'], 'servicio': escaner.OPORTUNIDADES[a]['servicio']} for a in plantillas.ANGULOS],
        'pasos': [{'id': k, 'titulo': v} for k, v in plantillas.PASOS.items()],
        'globales': [{'clave': k, 'titulo': v} for k, v in plantillas.GLOBALES.items()],
        'variables': [{'nombre': k, 'explicacion': v[0], 'ejemplo': v[1]} for k, v in plantillas.VARIABLES.items()],
        'plantillas': plantillas.estado(),
        'max_palabras': mensajes.MAX_PALABRAS,
        'imagen': plantillas.imagen_info(),
        'cta': plantillas.cta_estado(),
    }


@app.route('/api/contacto/cta', methods=['PUT'])
@solo_admin
def contacto_cta_guardar():
    try:
        plantillas.cta_guardar(request.get_json(silent=True) or {}, request.user['id'])
    except plantillas.PlantillaError as e:
        return jsonify({'error': str(e)}), 400
    print(f"[CONTACTO] {request.user['usuario']} modificó los enlaces de la llamada a la acción")
    return jsonify(_estado_contacto())


@app.route('/api/contacto/cta/vista-previa', methods=['POST'])
@solo_admin
def contacto_cta_vista():
    try:
        r = plantillas.cta_vista_previa(request.get_json(silent=True) or {},
                                        {'nombre': 'Clínica Dental Sol', 'agencia': ajustes.obtener('AGENCIA_NOMBRE') or '[TU AGENCIA]',
                                         'remitente': ajustes.obtener('REMITENTE_NOMBRE') or '[TU NOMBRE]'})
    except plantillas.PlantillaError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify(r)


@app.route('/api/contacto')
@solo_admin
def contacto_estado():
    return jsonify(_estado_contacto())


@app.route('/api/contacto/plantillas/<path:clave>', methods=['PUT'])
@solo_admin
def contacto_guardar(clave):
    d = request.get_json(silent=True) or {}
    try:
        plantillas.guardar(clave, d.get('asunto'), d.get('cuerpo'), request.user['id'])
    except plantillas.PlantillaError as e:
        return jsonify({'error': str(e)}), 400
    print(f"[CONTACTO] {request.user['usuario']} modificó el texto {clave}")
    return jsonify(_estado_contacto())


@app.route('/api/contacto/plantillas/<path:clave>', methods=['DELETE'])
@solo_admin
def contacto_restaurar(clave):
    try:
        plantillas.restaurar(clave)
    except plantillas.PlantillaError as e:
        return jsonify({'error': str(e)}), 404
    return jsonify(_estado_contacto())


@app.route('/api/contacto/vista-previa', methods=['POST'])
@solo_admin
def contacto_vista_previa():
    d = request.get_json(silent=True) or {}
    canal = d.get('canal') if d.get('canal') in ('email', 'whatsapp') else 'email'
    try:
        m = mensajes.vista_previa(str(d.get('clave') or ''), d.get('asunto'), d.get('cuerpo'), canal)
    except plantillas.PlantillaError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify({'asunto': m['asunto'], 'cuerpo': m['cuerpo'], 'palabras': m['palabras'], 'max_palabras': mensajes.MAX_PALABRAS})


@app.route('/api/contacto/firma-imagen')
def contacto_firma_imagen():
    img = plantillas.imagen()
    if not img:
        return jsonify({'error': 'No hay imagen de firma'}), 404
    r = Response(bytes(img['contenido']), mimetype=img['tipo'])
    r.headers['X-Content-Type-Options'] = 'nosniff'
    r.headers['Content-Security-Policy'] = "default-src 'none'; sandbox"
    r.headers['Cache-Control'] = 'private, no-cache'
    return r


@app.route('/api/contacto/firma-imagen', methods=['POST'])
@solo_admin
def contacto_firma_subir():
    f = request.files.get('imagen')
    if not f:
        return jsonify({'error': 'Elige una imagen'}), 400
    try:
        plantillas.guardar_imagen(f.read(plantillas.IMAGEN_MAX_BYTES + 1), f.filename, request.form.get('ancho') or 200, request.user['id'])
    except plantillas.PlantillaError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify(_estado_contacto())


@app.route('/api/contacto/firma-imagen', methods=['PATCH'])
@solo_admin
def contacto_firma_ancho():
    try:
        plantillas.cambiar_ancho((request.get_json(silent=True) or {}).get('ancho'))
    except plantillas.PlantillaError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify(_estado_contacto())


@app.route('/api/contacto/firma-imagen', methods=['DELETE'])
@solo_admin
def contacto_firma_quitar():
    plantillas.quitar_imagen()
    return jsonify(_estado_contacto())


@app.errorhandler(413)
def demasiado_grande(_e):
    return jsonify({'error': 'El archivo es demasiado grande'}), 413


# ---------------------------------------------------------------- Avisos por email (cuota de SerpAPI)

@app.route('/api/alertas/estado')
def alertas_estado():
    e = alertas.estado()
    e.update(puede_enviar=bool(correo.proveedor()), limite_dia=_envio_max(), enviados_hoy=_enviados_hoy())
    return jsonify(e)


@app.route('/api/alertas/prueba', methods=['POST'])
@solo_admin
def alertas_prueba():
    try:
        alertas.enviar_prueba()
    except correo.CorreoError as e:
        return jsonify({'error': str(e)}), (429 if str(e).startswith('Espera') else 502)
    return jsonify({'ok': True, 'destinos': [correo.enmascarar(x) for x in correo.destinatarios()]})


@app.route('/api/leads/<int:lead_id>/redes', methods=['POST'])
def buscar_redes(lead_id):
    """Busca el Instagram/Facebook del negocio en Google (1 crédito de SerpAPI, con caché) y guarda
    lo que el propio negocio publicó en su bio: perfil, email, WhatsApp, teléfono."""
    L = db.leads
    with db.engine.connect() as conn:
        r = conn.execute(select(L).where(L.c.id == lead_id)).mappings().first()
    if not r:
        return jsonify({'error': 'Lead no encontrado'}), 404
    try:
        res = redes.buscar_perfiles(r['nombre'], r['ciudad'] or '', cache=radar.CacheDB())
    except redes.RedesError as e:
        return jsonify({'error': str(e)}), 502

    db.registrar_consumo('redes', res['creditos'], 0 if res['creditos'] else 1, request.user['id'],
                         r['ciudad'], r['nicho'], lead_id, 'manual')
    radar.aplicar_redes(lead_id, res)
    out = detalle_lead(lead_id).get_json()
    out['redes_resultado'] = res
    return jsonify(out)


@app.route('/api/redes/lote/candidatos')
def candidatos_lote():
    prioridad = request.args.get('prioridad')
    return jsonify({'candidatos': radar.contar_candidatos_redes(prioridad), 'max_creditos': radar.LOTE_MAX_CREDITOS})


@app.route('/api/redes/lote', methods=['POST'])
def lanzar_lote_redes():
    """Busca redes de varios leads (nuevos, sin email), de mayor a menor puntuación, hasta un tope de
    créditos de SerpAPI fijado por quien lanza el lote. Sin IA: solo consultas a Google."""
    d = request.get_json(silent=True) or {}
    prioridad = d.get('prioridad') if d.get('prioridad') in db.PRIORIDADES else None
    try:
        tope = int(d.get('max_creditos'))
    except (TypeError, ValueError):
        return jsonify({'error': 'Indica un tope de créditos (número entero)'}), 400
    if tope < 1:
        return jsonify({'error': 'El tope debe ser al menos 1 crédito'}), 400
    key = ajustes.obtener('SERPAPI_KEY')
    if not key or key == 'tu_api_key_aqui':
        return jsonify({'error': 'La clave de SerpAPI no está configurada (Ajustes → Motor de búsqueda)'}), 400
    previo = radar.en_curso_lote(request.user['id'])
    if previo:
        return jsonify({'job_id': previo['id'], 'ya_en_curso': True}), 200
    n = radar.contar_candidatos_redes(prioridad)
    if not n:
        return jsonify({'error': 'No hay leads nuevos sin email pendientes de buscar con ese filtro'}), 400
    job_id = radar.iniciar_lote_redes(request.user['id'], prioridad, tope)
    return jsonify({'job_id': job_id, 'candidatos': n, 'max_creditos': min(tope, radar.LOTE_MAX_CREDITOS)}), 202


@app.route('/api/redes/lote/<job_id>')
def estado_lote_redes(job_id):
    job = radar.estado(job_id)
    if not job or job['user_id'] != request.user['id'] or job.get('tipo') != 'redes':
        return jsonify({'error': 'Búsqueda no encontrada'}), 404
    return jsonify({'estado': job['estado'], 'etapa': job['etapa'], 'progreso': job['progreso'],
                    'error': job['error'], 'resultado': job['resultado']})


@app.route('/api/leads.csv')
def exportar_csv():
    with db.engine.connect() as conn:
        nombres = _nombres_usuarios(conn)
        rows = conn.execute(select(db.leads).order_by(db.leads.c.id)).mappings().all()

    def seguro(v):  # evita inyección de fórmulas al abrir en Excel
        v = '' if v is None else str(v)
        return "'" + v if v[:1] in ('=', '+', '-', '@', '\t', '\r') else v

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['Nombre', 'Teléfono', 'Email', 'Dirección', 'Nicho', 'Ciudad', 'País', 'Estado',
                'Canal contacto', 'Asignado a', 'Contactado', 'Próximo seguimiento', 'Notas',
                'Prioridad', 'Score', 'Oportunidades', 'Tiene web', 'URL de la web', 'Otro enlace de Maps (red, directorio)',
                'Rating', 'Reseñas'])
    for r in rows:
        w.writerow([seguro(x) for x in (
            r['nombre'], r['telefono'], r['email'], r['direccion'], r['nicho'], r['ciudad'], r['pais'],
            r['estado'], r['canal_contacto'], nombres.get(r['asignado_a'], ''),
            _iso(r['contactado_en']), _iso(r['proximo_seguimiento']), r['notas'], r['prioridad'], r['score'],
            ', '.join(o['titulo'] for o in _json(r['oportunidades'], [])), 'Sí' if r['tiene_web'] else 'No',
            r['web_url'] if r['tiene_web'] else '', '' if r['tiene_web'] else r['web_url'], r['rating'],
            r['resenas'])])
    return Response('﻿' + buf.getvalue(), mimetype='text/csv; charset=utf-8',
                    headers={'Content-Disposition': 'attachment; filename=leads.csv'})


# ---------------------------------------------------------------- Analítica

def por_oportunidad(rows):
    """Qué tipo de oportunidad convierte mejor (un lead cuenta en cada oportunidad que tiene)."""
    g = {}
    for r in rows:
        for o in _json(r['oportunidades'], []):
            d = g.setdefault(o['tipo'], {'nombre': o['titulo'], 'total': 0, 'contactados': 0,
                                         'respondieron': 0, 'cerrados': 0})
            d['total'] += 1
            d['contactados'] += r['estado'] != 'nuevo'
            d['respondieron'] += r['estado'] in ('respondio', 'reunion', 'cerrado')
            d['cerrados'] += r['estado'] == 'cerrado'
    out = sorted(g.values(), key=lambda d: -d['total'])
    for d in out:
        d['tasa_respuesta'] = round(100 * d['respondieron'] / d['contactados'], 1) if d['contactados'] else 0.0
    return out


@app.route('/api/analitica')
def analitica():
    with db.engine.connect() as conn:
        nombres = _nombres_usuarios(conn)
        L = db.leads.c
        rows = conn.execute(select(L.estado, L.canal_contacto, L.asignado_a, L.nicho, L.ciudad, L.prioridad, L.plantilla,
                                   L.proximo_seguimiento, L.oportunidades)).mappings().all()
        ev = conn.execute(select(db.contactos.c.estado, db.contactos.c.fecha)
                          .where(db.contactos.c.estado == 'contactado')).all()

    por_estado = Counter(r['estado'] for r in rows)
    contactados = [r for r in rows if r['estado'] != 'nuevo']
    respondieron = [r for r in rows if r['estado'] in ('respondio', 'reunion', 'cerrado')]
    cerrados = [r for r in rows if r['estado'] == 'cerrado']

    def pct(a, b):
        return round(100 * a / b, 1) if b else 0.0

    def agrupar(clave):
        g = {}
        for r in rows:
            k = clave(r) or '—'
            d = g.setdefault(k, {'nombre': k, 'total': 0, 'contactados': 0, 'respondieron': 0, 'cerrados': 0})
            d['total'] += 1
            d['contactados'] += r['estado'] != 'nuevo'
            d['respondieron'] += r['estado'] in ('respondio', 'reunion', 'cerrado')
            d['cerrados'] += r['estado'] == 'cerrado'
        out = list(g.values())
        for d in out:
            d['tasa_respuesta'] = pct(d['respondieron'], d['contactados'])
        return sorted(out, key=lambda d: (-d['total'], d['nombre']))

    # Contactos por semana (últimas 8, lunes como inicio)
    hoy = date.today()
    lunes = hoy - timedelta(days=hoy.weekday())
    semanas = [lunes - timedelta(weeks=i) for i in range(7, -1, -1)]
    conteo = {s: 0 for s in semanas}
    for estado, fecha in ev:
        if estado == 'contactado' and fecha:
            s = fecha.date() - timedelta(days=fecha.date().weekday())
            if s in conteo:
                conteo[s] += 1

    pendientes = sum(1 for r in rows if r['proximo_seguimiento'] and r['proximo_seguimiento'] <= hoy
                     and r['estado'] in ('contactado', 'respondio'))

    por_usuario = agrupar(lambda r: nombres.get(r['asignado_a']) if r['asignado_a'] else None)
    for d in por_usuario:
        if d['nombre'] == '—':
            d['nombre'] = 'Sin asignar'

    return jsonify({
        'totales': {
            'leads': len(rows), 'contactados': len(contactados), 'respondieron': len(respondieron),
            'cerrados': len(cerrados), 'tasa_contacto': pct(len(contactados), len(rows)),
            'tasa_respuesta': pct(len(respondieron), len(contactados)),
            'tasa_cierre': pct(len(cerrados), len(contactados)), 'seguimientos_pendientes': pendientes,
        },
        'embudo': [{'estado': e, 'total': por_estado[e]} for e in db.ESTADOS],
        'por_canal': [d for d in agrupar(lambda r: r['canal_contacto']) if d['nombre'] != '—'],
        'por_nicho': agrupar(lambda r: r['nicho'])[:10],
        'por_ciudad': agrupar(lambda r: r['ciudad'])[:10],
        'por_prioridad': agrupar(lambda r: (r['prioridad'] or '').capitalize()),
        'por_plantilla': agrupar(lambda r: r['plantilla'])[:12],
        'por_oportunidad': por_oportunidad(rows),
        'por_usuario': por_usuario,
        'por_semana': [{'semana': s.isoformat(), 'total': conteo[s]} for s in semanas],
    })


# ---------------------------------------------------------------- Panel analítico

_cuenta = {'t': 0.0, 'd': None}


def _dt(v):
    return v.isoformat() if v else None


_DATOS = {'huella': None, 'cuerpo': None}   # último panel construido (todo menos «yo», que es de cada usuario)


def _huella_panel(conn, nombres):
    """Resumen barato (3 consultas con agregados) de todo lo que alimenta el panel: si no cambia, no se recalcula nada.
    Toda escritura de un lead actualiza actualizado_en y todo cambio de estado añade un contacto, así que no hay datos viejos."""
    L = db.leads.c
    a = tuple(conn.execute(select(func.count(), func.max(L.actualizado_en), func.max(L.id))).one())
    c = tuple(conn.execute(select(func.count(), func.max(db.contactos.c.id))).one())
    k = tuple(conn.execute(select(func.count(), func.max(db.consumo.c.id))).one())
    crudo = repr((a, c, k, sorted(nombres.items()), alertas.cuota_configurada(), date.today().isoformat()))
    return hashlib.md5(crudo.encode('utf-8')).hexdigest()


def _columnas(filas, nombres, transformar=None):
    """Filas -> {columna: [valores]}. El formato por columnas no repite los nombres en cada registro (el JSON pesa
    menos de la mitad y se arma más rápido); el navegador lo vuelve a convertir en registros."""
    cols = list(zip(*filas)) if filas else [()] * len(nombres)
    transformar = transformar or {}
    return {n: ([transformar[n](x) for x in c] if n in transformar else list(c)) for n, c in zip(nombres, cols)}


def _tipos_opp(v):
    return [o.get('tipo') for o in _json(v, []) if isinstance(o, dict)]


@app.route('/api/analitica/datos')
def analitica_datos():
    """Registros compactos (por columnas) para que el panel filtre y recalcule en el navegador (filtros cruzados).
    Con ETag: si nada cambió desde la última vez, responde 304 sin construir nada."""
    L = db.leads
    yo = json.dumps({'id': request.user['id'], 'rol': request.user['rol']}, separators=(',', ':'))
    with db.engine.connect() as conn:
        nombres = _nombres_usuarios(conn)
        huella = _huella_panel(conn, nombres)
        etag = f'W/"{huella}-{request.user["id"]}"'
        if request.headers.get('If-None-Match') == etag:
            return Response(status=304, headers={'ETag': etag, 'Cache-Control': 'private, no-cache'})
        if _DATOS['huella'] != huella:
            leads_ = conn.execute(select(
                L.c.id, L.c.nombre, L.c.creado_en, L.c.estado, L.c.contactado_en, L.c.canal_contacto, L.c.asignado_a,
                L.c.nicho, L.c.ciudad, L.c.prioridad, L.c.score, L.c.ticket, L.c.oportunidades, L.c.plantilla, L.c.email,
                L.c.rating, L.c.resenas, L.c.proximo_seguimiento
            ).order_by(L.c.id.desc()).limit(5000)).all()
            eventos = conn.execute(select(db.contactos.c.lead_id, db.contactos.c.estado, db.contactos.c.fecha,
                                          db.contactos.c.usuario_id, db.contactos.c.canal)
                                   .order_by(db.contactos.c.id.desc()).limit(30000)).all()
            consumo_ = conn.execute(select(db.consumo.c.fecha, db.consumo.c.tipo, db.consumo.c.creditos, db.consumo.c.ahorrados,
                                           db.consumo.c.usuario_id, db.consumo.c.ciudad, db.consumo.c.sector)
                                    .order_by(db.consumo.c.id.desc()).limit(30000)).all()
            usuarios_ = dict(nombres)
            usuarios_[0] = 'Sin asignar'
            panel = {
                'leads': _columnas(leads_, ['id', 'nombre', 'creado', 'estado', 'contactado', 'canal', 'usuario', 'sector', 'ciudad',
                                            'prioridad', 'score', 'ticket', 'oportunidades', 'plantilla', 'email', 'rating', 'resenas',
                                            'seguimiento'],
                                   {'creado': _dt, 'contactado': _dt, 'usuario': lambda x: x or 0, 'sector': lambda x: x or '—',
                                    'ciudad': lambda x: x or '—', 'prioridad': lambda x: x or 'baja', 'score': lambda x: x or 0,
                                    'oportunidades': _tipos_opp, 'plantilla': lambda x: x or '', 'email': bool, 'seguimiento': _iso}),
                'eventos': _columnas(eventos, ['lead', 'estado', 'fecha', 'usuario', 'canal'], {'fecha': _dt, 'usuario': lambda x: x or 0}),
                'consumo': _columnas(consumo_, ['fecha', 'tipo', 'creditos', 'ahorrados', 'usuario', 'ciudad', 'sector'],
                                     {'fecha': _dt, 'usuario': lambda x: x or 0, 'ciudad': lambda x: x or '—', 'sector': lambda x: x or '—'}),
                'usuarios': {str(k): v for k, v in usuarios_.items()},
                'config': {'cuota_mes': alertas.cuota_configurada(), 'hoy': date.today().isoformat()},
            }
            _DATOS.update(huella=huella, cuerpo=json.dumps(panel, ensure_ascii=False, separators=(',', ':')))
        cuerpo = _DATOS['cuerpo']
    resp = Response(cuerpo[:-1] + ',"yo":' + yo + '}', mimetype='application/json')
    resp.headers['ETag'] = etag
    resp.headers['Cache-Control'] = 'private, no-cache'
    return resp


# ---------------------------------------------------------------- Vistas guardadas

PRESETS_VISTA = {'mes', 'mesant', '3m', '6m', '12m', 'todo', 'custom'}
LISTAS_VISTA = ('ciudad', 'sector', 'usuario', 'prioridad', 'oportunidad')
MAX_VISTAS_POR_USUARIO = 30


def _filtros_validos(d):
    """Devuelve los filtros normalizados o None si no tienen la forma esperada (nunca se guarda
    nada que el panel no pueda interpretar)."""
    if not isinstance(d, dict) or d.get('preset') not in PRESETS_VISTA:
        return None
    out = {'preset': d['preset']}
    for k in ('desde', 'hasta'):
        v = d.get(k)
        if v in (None, ''):
            out[k] = None
        elif isinstance(v, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', v):
            try:
                date.fromisoformat(v)
            except ValueError:
                return None
            out[k] = v
        else:
            return None
    if out['preset'] != 'custom':
        out['desde'] = out['hasta'] = None
    for k in LISTAS_VISTA:
        v = d.get(k, [])
        if not isinstance(v, list) or len(v) > 50 or not all(isinstance(x, str) for x in v):
            return None
        out[k] = [x[:120] for x in v]
    sc = d.get('score')
    if sc is None:
        out['score'] = None
    elif (isinstance(sc, list) and len(sc) == 2 and all(isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 100 for x in sc)
          and sc[0] <= sc[1]):
        out['score'] = sc
    else:
        return None
    ui = d.get('ui') if isinstance(d.get('ui'), dict) else {}
    out['ui'] = {
        'consumoModo': ui.get('consumoModo') if ui.get('consumoModo') in ('mes', 'dia') else 'mes',
        'heat': ui.get('heat') if ui.get('heat') in ('leads', 'tasa', 'creditos') else 'leads',
        'rend': ui.get('rend') if ui.get('rend') in ('usuario', 'canal', 'sector') else 'usuario',
    }
    return out


def _vista_dict(r, nombres, yo):
    propia = r['usuario_id'] == yo['id']
    return {'id': r['id'], 'nombre': r['nombre'], 'filtros': _json(r['filtros'], {}), 'compartida': bool(r['compartida']),
            'predeterminada': bool(r['predeterminada']) and propia, 'propia': propia,
            'autor': nombres.get(r['usuario_id'], '—'), 'puede_borrar': propia or yo['rol'] == 'admin'}


@app.route('/api/vistas')
def listar_vistas():
    V = db.vistas
    with db.engine.connect() as conn:
        nombres = _nombres_usuarios(conn)
        rows = conn.execute(select(V).where(or_(V.c.usuario_id == request.user['id'], V.c.compartida.is_(True)))
                            .order_by(V.c.nombre)).mappings().all()
    return jsonify({'vistas': [_vista_dict(r, nombres, request.user) for r in rows]})


@app.route('/api/vistas', methods=['POST'])
def crear_vista():
    d = request.get_json(silent=True) or {}
    nombre = re.sub(r'\s+', ' ', str(d.get('nombre') or '')).strip()
    if not nombre or len(nombre) > 60:
        return jsonify({'error': 'El nombre es obligatorio (máximo 60 caracteres)'}), 400
    filtros = _filtros_validos(d.get('filtros'))
    if filtros is None:
        return jsonify({'error': 'Los filtros de la vista no son válidos'}), 400
    V, yo = db.vistas, request.user
    with db.engine.begin() as conn:
        propias = conn.execute(select(V.c.id, V.c.nombre).where(V.c.usuario_id == yo['id'])).all()
        if len(propias) >= MAX_VISTAS_POR_USUARIO:
            return jsonify({'error': f'Máximo {MAX_VISTAS_POR_USUARIO} vistas guardadas: elimina alguna'}), 400
        if any(p.nombre.lower() == nombre.lower() for p in propias):
            return jsonify({'error': 'Ya tienes una vista con ese nombre'}), 409
        nueva = conn.execute(insert(V).values(
            usuario_id=yo['id'], nombre=nombre, filtros=json.dumps(filtros, ensure_ascii=False),
            compartida=bool(d.get('compartida')), predeterminada=False, creado_en=db.ahora())).inserted_primary_key[0]
        r = conn.execute(select(V).where(V.c.id == nueva)).mappings().first()
        nombres = _nombres_usuarios(conn)
    return jsonify(_vista_dict(r, nombres, yo)), 201


@app.route('/api/vistas/<int:vista_id>', methods=['PATCH'])
def editar_vista(vista_id):
    """Solo su autor puede cambiarla: marcarla como predeterminada (una por usuario) o compartirla."""
    d = request.get_json(silent=True) or {}
    V, yo = db.vistas, request.user
    with db.engine.begin() as conn:
        r = conn.execute(select(V).where(V.c.id == vista_id)).mappings().first()
        if not r:
            return jsonify({'error': 'Vista no encontrada'}), 404
        if r['usuario_id'] != yo['id']:
            if not r['compartida']:
                return jsonify({'error': 'Vista no encontrada'}), 404
            return jsonify({'error': 'Solo su autor puede modificar la vista'}), 403
        cambios = {}
        if 'compartida' in d:
            cambios['compartida'] = bool(d['compartida'])
        if 'predeterminada' in d:
            if d['predeterminada']:
                conn.execute(update(V).where(V.c.usuario_id == yo['id']).values(predeterminada=False))
            cambios['predeterminada'] = bool(d['predeterminada'])
        if not cambios:
            return jsonify({'error': 'Nada que actualizar'}), 400
        conn.execute(update(V).where(V.c.id == vista_id).values(**cambios))
        r = conn.execute(select(V).where(V.c.id == vista_id)).mappings().first()
        nombres = _nombres_usuarios(conn)
    return jsonify(_vista_dict(r, nombres, yo))


@app.route('/api/vistas/<int:vista_id>', methods=['DELETE'])
def borrar_vista(vista_id):
    V, yo = db.vistas, request.user
    with db.engine.begin() as conn:
        r = conn.execute(select(V).where(V.c.id == vista_id)).mappings().first()
        if not r:
            return jsonify({'error': 'Vista no encontrada'}), 404
        if r['usuario_id'] != yo['id'] and yo['rol'] != 'admin':
            if not r['compartida']:
                return jsonify({'error': 'Vista no encontrada'}), 404
            return jsonify({'error': 'Solo su autor o un administrador puede eliminarla'}), 403
        conn.execute(db.vistas.delete().where(V.c.id == vista_id))
    return jsonify({'ok': True})


@app.route('/api/serpapi/cuenta')
def serpapi_cuenta():
    """Estado real de la cuenta de SerpAPI. Su API de cuenta no consume créditos; se cachea 5 minutos."""
    if time.time() - _cuenta['t'] < 300 and _cuenta['d'] is not None:
        return jsonify(_cuenta['d'])
    key = ajustes.obtener('SERPAPI_KEY')
    if not key or key == 'tu_api_key_aqui':
        return jsonify({'disponible': False, 'motivo': 'La clave de SerpAPI no está configurada'})
    try:
        r = requests.get('https://serpapi.com/account', params={'api_key': key}, timeout=10)
        r.raise_for_status()
        d = r.json()
        out = {'disponible': True, 'plan': d.get('plan_name'), 'cuota': d.get('searches_per_month'),
               'usadas': d.get('this_month_usage'), 'restantes': d.get('total_searches_left')}
    except (requests.RequestException, ValueError):
        # No se devuelve el texto del error: incluiría la URL con la clave
        out = {'disponible': False, 'motivo': 'No se pudo consultar la cuenta de SerpAPI'}
    _cuenta.update(t=time.time(), d=out)
    alertas.recordar_cuenta(out)
    alertas.revisar()  # la cuenta real puede incluir consumo ajeno a la app
    return jsonify(out)


@app.route('/api/consumo.csv')
def exportar_consumo():
    with db.engine.connect() as conn:
        nombres = _nombres_usuarios(conn)
        rows = conn.execute(select(db.consumo).order_by(db.consumo.c.id)).mappings().all()

    def seguro(v):
        v = '' if v is None else str(v)
        return "'" + v if v[:1] in ('=', '+', '-', '@', '\t', '\r') else v

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['Fecha (UTC)', 'Tipo', 'Créditos usados', 'Créditos ahorrados (caché)', 'Usuario', 'Ciudad',
                'Sector', 'Detalle'])
    for r in rows:
        w.writerow([seguro(x) for x in (_dt(r['fecha']), r['tipo'], r['creditos'], r['ahorrados'],
                                        nombres.get(r['usuario_id'], ''), r['ciudad'], r['sector'], r['detalle'])])
    return Response('\ufeff' + buf.getvalue(), mimetype='text/csv; charset=utf-8',
                    headers={'Content-Disposition': 'attachment; filename=consumo_serpapi.csv'})


# ---------------------------------------------------------------- Ajustes (solo administradores)

@app.route('/api/ajustes')
@solo_admin
def ver_ajustes():
    return jsonify(ajustes.estado())


@app.route('/api/ajustes', methods=['PUT'])
@solo_admin
def guardar_ajustes():
    d = request.get_json(silent=True) or {}
    valores, borrar, importar = d.get('valores') or {}, d.get('borrar') or [], d.get('importar') or []
    if (not isinstance(valores, dict) or not isinstance(borrar, list) or not isinstance(importar, list)
            or not all(isinstance(k, str) for k in [*valores, *borrar, *importar])
            or not all(v is None or isinstance(v, (str, int)) for v in valores.values())):
        return jsonify({'error': 'Formato de ajustes no válido'}), 400
    try:
        tocados = ajustes.guardar(valores, borrar, importar, request.user['id'])
    except ajustes.AjusteError as e:
        return jsonify({'error': str(e)}), 400
    if not tocados:
        return jsonify({'error': 'No hay cambios que guardar'}), 400
    if 'SERPAPI_KEY' in tocados:  # otra clave => otra cuenta: se olvida la consulta anterior
        _cuenta.update(t=0.0, d=None)
        alertas.recordar_cuenta(None)
    print(f"[AJUSTES] {request.user['usuario']} modificó: {', '.join(tocados)}")  # nunca se imprimen los valores
    return jsonify(dict(ajustes.estado(), guardados=tocados))


@app.route('/api/ajustes/probar/serpapi', methods=['POST'])
@solo_admin
def probar_serpapi():
    """Comprueba la clave consultando la cuenta de SerpAPI (no gasta créditos)."""
    key = ajustes.obtener('SERPAPI_KEY')
    if not key or key == 'tu_api_key_aqui':
        return jsonify({'error': 'Todavía no hay una clave de SerpAPI configurada'}), 400
    try:
        r = requests.get('https://serpapi.com/account', params={'api_key': key}, timeout=10)
        if r.status_code in (401, 403):
            return jsonify({'error': 'SerpAPI rechazó la clave: revisa que esté bien copiada'}), 400
        r.raise_for_status()
        d = r.json()
    except (requests.RequestException, ValueError):
        return jsonify({'error': 'No se pudo consultar SerpAPI ahora mismo'}), 502
    out = {'disponible': True, 'plan': d.get('plan_name'), 'cuota': d.get('searches_per_month'),
           'usadas': d.get('this_month_usage'), 'restantes': d.get('total_searches_left')}
    _cuenta.update(t=time.time(), d=out)
    alertas.recordar_cuenta(out)
    return jsonify(dict(out, ok=True))


# ---------------------------------------------------------------- Usuarios

@app.route('/api/usuarios')
def listar_usuarios():
    """Cualquier usuario ve la lista (para asignar leads); solo datos básicos."""
    with db.engine.connect() as conn:
        rows = conn.execute(select(db.usuarios).order_by(db.usuarios.c.nombre)).mappings().all()
    return jsonify({'usuarios': [{'id': r['id'], 'usuario': r['usuario'], 'nombre': r['nombre'],
                                  'rol': r['rol'], 'activo': r['activo']} for r in rows]})


@app.route('/api/usuarios', methods=['POST'])
@solo_admin
def crear_usuario():
    d = request.get_json(silent=True) or {}
    usuario = (d.get('usuario') or '').strip().lower()
    nombre = (d.get('nombre') or '').strip()
    password = d.get('password') or ''
    rol = d.get('rol', 'usuario')
    if not usuario or not nombre:
        return jsonify({'error': 'Usuario y nombre son obligatorios'}), 400
    if not usuario.replace('_', '').replace('.', '').replace('-', '').isalnum() or len(usuario) > 60:
        return jsonify({'error': 'El usuario solo admite letras, números, punto, guion y guion bajo'}), 400
    if len(password) < 8:
        return jsonify({'error': 'La contraseña debe tener al menos 8 caracteres'}), 400
    if rol not in db.ROLES:
        return jsonify({'error': 'Rol no válido'}), 400
    try:
        with db.engine.begin() as conn:
            conn.execute(insert(db.usuarios).values(
                usuario=usuario, nombre=nombre[:120], password_hash=generate_password_hash(password),
                rol=rol, activo=True, creado_en=db.ahora()))
    except IntegrityError:
        return jsonify({'error': 'Ese usuario ya existe'}), 409
    invalidar_usuarios()
    return jsonify({'ok': True}), 201


@app.route('/api/usuarios/<int:uid>', methods=['PATCH'])
@solo_admin
def editar_usuario(uid):
    d = request.get_json(silent=True) or {}
    cambios = {}
    if 'activo' in d:
        cambios['activo'] = bool(d['activo'])
    if 'rol' in d:
        if d['rol'] not in db.ROLES:
            return jsonify({'error': 'Rol no válido'}), 400
        cambios['rol'] = d['rol']
    if d.get('password'):
        if len(d['password']) < 8:
            return jsonify({'error': 'La contraseña debe tener al menos 8 caracteres'}), 400
        cambios['password_hash'] = generate_password_hash(d['password'])
    if uid == request.user['id'] and (cambios.get('activo') is False or cambios.get('rol') == 'usuario'):
        return jsonify({'error': 'No puedes desactivarte ni quitarte el rol de administrador'}), 400
    if not cambios:
        return jsonify({'error': 'Nada que actualizar'}), 400
    with db.engine.begin() as conn:
        res = conn.execute(update(db.usuarios).where(db.usuarios.c.id == uid).values(**cambios))
        if not res.rowcount:
            return jsonify({'error': 'Usuario no encontrado'}), 404
    invalidar_usuarios()
    return jsonify({'ok': True})


if __name__ == '__main__':
    # Solo se usa en desarrollo local (python app.py). En producción (Render)
    # gunicorn importa `app` directamente y este bloque no se ejecuta.
    puerto = int(os.environ.get('PORT', 5000))
    debug = os.environ.get('FLASK_DEBUG', 'false').lower() == 'true'
    app.run(debug=debug, host='0.0.0.0', port=puerto)
