"""Stremio Parents Guide: clasificaciones por edad con datos de TMDB.

Regla de seguridad: un título sin clasificación oficial nunca se da por apto.
"""
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor

import requests
from flask import Flask, jsonify, request
from flask_caching import Cache

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
cache = Cache(app, config={'CACHE_TYPE': 'simple'})

ALLOWED_AGE = int(os.getenv('ALLOWED_AGE', 13))
TMDB_URL = 'https://api.themoviedb.org/3'
TMDB_IMG = 'https://image.tmdb.org/t/p/w500'
LANG = 'es-MX'
ATTRIBUTION = ('Este producto usa la API de TMDB, pero no está avalado '
               'ni certificado por TMDB.')

# Edad mínima por clasificación. Si hay datos de ambos países manda la más estricta.
AGES = {
    'movie': {
        'US': {'G': 0, 'PG': 8, 'PG13': 13, 'R': 17, 'NC17': 18},
        'MX': {'AA': 0, 'A': 0, 'B': 12, 'B15': 15, 'C': 18, 'D': 18},
    },
    'series': {
        'US': {'TVY': 0, 'TVG': 0, 'TVY7': 7, 'TVPG': 10, 'TV14': 14, 'TVMA': 17},
        'MX': {'AA': 0, 'A': 0, 'B': 12, 'B15': 15, 'C': 18, 'D': 18},
    },
}

MANIFEST = {
    'id': 'com.beast.getparentsguide',
    'version': '2.0.0',
    'name': 'Get Parents Guide',
    'description': f'Clasificación por edad de películas y series. {ATTRIBUTION}',
    'catalogs': [
        {'type': 'movie', 'id': 'gpg_movies_catalog', 'name': 'Películas aptas'},
        {'type': 'series', 'id': 'gpg_series_catalog', 'name': 'Series aptas'},
        {'type': 'movie', 'id': 'gpg_search_movie', 'name': 'Búsqueda apta',
         'extra': [{'name': 'search', 'isRequired': True}]},
        {'type': 'series', 'id': 'gpg_search_series', 'name': 'Búsqueda apta',
         'extra': [{'name': 'search', 'isRequired': True}]},
    ],
    'types': ['movie', 'series'],
    'resources': [
        {'name': 'meta', 'types': ['movie', 'series'], 'idPrefixes': ['gpg']},
        {'name': 'stream', 'types': ['movie', 'series'], 'idPrefixes': ['tt']},
        'catalog',
    ],
}


class TMDBError(Exception):
    """TMDB no está configurado o no respondió. El mensaje nunca lleva la clave."""


def respond_with(data, status=200, max_age=0):
    resp = jsonify(data)
    resp.headers['Access-Control-Allow-Origin'] = '*'
    resp.headers['Access-Control-Allow-Headers'] = '*'
    resp.headers['Cache-Control'] = f'public, max-age={max_age}' if max_age else 'no-store'
    return resp, status


def tmdb(path, **params):
    key = os.getenv('TMDB_API_KEY', '').strip()
    if not key:
        raise TMDBError('Falta TMDB_API_KEY')
    headers = {}
    if key.startswith('eyJ'):  # token de lectura (v4)
        headers['Authorization'] = f'Bearer {key}'
    else:                      # clave de API (v3)
        params['api_key'] = key
    try:
        r = requests.get(f'{TMDB_URL}{path}', params=params, headers=headers, timeout=8)
    except requests.RequestException as e:
        # Solo el tipo: el texto de la excepción incluye la URL con la clave.
        raise TMDBError(f'Sin conexión con TMDB ({type(e).__name__})') from None
    if r.status_code != 200:
        raise TMDBError(f'TMDB respondió {r.status_code}')
    try:
        return r.json()
    except ValueError:
        raise TMDBError('Respuesta no válida de TMDB') from None


def certifications(kind, details):
    """Clasificaciones reconocidas: [(país, clasificación, edad)]."""
    found = {}
    if kind == 'movie':
        rows = [(c.get('iso_3166_1'), d.get('certification'))
                for c in details.get('release_dates', {}).get('results', [])
                for d in c.get('release_dates', [])]
    else:
        rows = [(c.get('iso_3166_1'), c.get('rating'))
                for c in details.get('content_ratings', {}).get('results', [])]
    for country, label in rows:
        norm = re.sub(r'[^A-Z0-9]', '', (label or '').upper())
        age = AGES[kind].get(country, {}).get(norm)
        if age is not None:
            found[(country, label)] = age
    return [(c, l, a) for (c, l), a in found.items()]


@cache.memoize(timeout=3600)
def get_details(kind, tmdb_id):
    path = 'movie' if kind == 'movie' else 'tv'
    ratings = 'release_dates' if kind == 'movie' else 'content_ratings'
    d = tmdb(f'/{path}/{tmdb_id}', language=LANG,
             append_to_response=f'{ratings},external_ids')
    certs = certifications(kind, d)
    if d.get('adult'):
        certs.append(('TMDB', 'Adultos', 18))
    return {
        'imdb_id': d.get('external_ids', {}).get('imdb_id') or d.get('imdb_id'),
        'title': d.get('title') or d.get('name') or 'Sin título',
        'overview': d.get('overview') or '',
        'poster': f"{TMDB_IMG}{d['poster_path']}" if d.get('poster_path') else None,
        'certs': certs,
        'age': max((c[2] for c in certs), default=None),
    }


@cache.memoize(timeout=3600)
def find_by_imdb(kind, imdb_id):
    data = tmdb(f'/find/{imdb_id}', external_source='imdb_id')
    results = data.get('movie_results' if kind == 'movie' else 'tv_results') or []
    return results[0]['id'] if results else None


def lookup(kind, raw_id):
    """Acepta tt123, tt123:1:2 y gpg-tt123. Devuelve None si TMDB no lo conoce."""
    match = re.search(r'tt\d+', raw_id)
    if not match:
        return None
    tmdb_id = find_by_imdb(kind, match.group())
    return get_details(kind, tmdb_id) if tmdb_id else None


def is_allowed(info):
    return bool(info) and info['age'] is not None and info['age'] <= ALLOWED_AGE


def verdict(info):
    if not info or info['age'] is None:
        return '❔ Sin información: no se puede confirmar que sea apta'
    labels = ', '.join(f'{label} ({country})' for country, label, _ in info['certs'])
    age = 'todo público' if info['age'] == 0 else f"{info['age']}+"
    icon = '✅ Apta' if is_allowed(info) else '⛔ No apta'
    return f'{icon} para {ALLOWED_AGE} años · {age} · {labels}'


def candidates(kind, search=None):
    path = 'movie' if kind == 'movie' else 'tv'
    if search:
        return tmdb(f'/search/{path}', query=search, language=LANG,
                    include_adult='false').get('results', [])
    params = {'language': LANG, 'sort_by': 'popularity.desc', 'include_adult': 'false'}
    if kind == 'movie':
        fits = [(a, c) for c, a in (('G', 0), ('PG', 8), ('PG-13', 13), ('R', 17), ('NC-17', 18))
                if a <= ALLOWED_AGE]
        params.update({'certification_country': 'US', 'certification.lte': fits[-1][1]})
    elif ALLOWED_AGE < 13:
        params['with_genres'] = '10762|10751'  # infantil o familiar
    return tmdb(f'/discover/{path}', **params).get('results', [])


def build_catalog(kind, search=None):
    items = candidates(kind, search)[:20]

    def load(item):
        try:
            return get_details(kind, item['id'])
        except TMDBError as e:
            logger.warning('Título omitido: %s', e)
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        infos = list(pool.map(load, items))
    return [{
        'id': f"gpg-{i['imdb_id']}",
        'type': kind,
        'name': i['title'],
        'poster': i['poster'],
        'description': f"{verdict(i)}\n\n{i['overview']}",
    } for i in infos if is_allowed(i) and i['imdb_id']]


@app.route('/')
def root():
    return respond_with({'status': 'working',
                         'tmdb_configured': bool(os.getenv('TMDB_API_KEY', '').strip())})


@app.route('/manifest.json')
def addon_manifest_route():
    return respond_with(MANIFEST, max_age=3600)


@app.route('/meta/<any(movie, series):kind>/<id>.json')
def addon_meta(kind, id):
    imdb = re.search(r'tt\d+', id)
    if not imdb:
        return respond_with({'meta': None}, 404)
    try:
        info = lookup(kind, id)
    except TMDBError as e:
        logger.error('meta: %s', e)
        info = None
    meta = {
        'id': id,
        'type': kind,
        'name': info['title'] if info else 'Sin información',
        'description': '\n\n'.join(filter(None, [
            verdict(info), info['overview'] if info else '', ATTRIBUTION])),
        'links': [{'name': 'Ver ficha en Stremio', 'category': 'Título',
                   'url': f'stremio:///detail/{kind}/{imdb.group()}'}],
    }
    if info and info['poster']:
        meta['poster'] = info['poster']
    known = bool(info) and info['age'] is not None
    return respond_with({'meta': meta}, max_age=3600 if known else 0)


@app.route('/stream/<any(movie, series):kind>/<id>.json')
def addon_stream(kind, id):
    imdb = re.match(r'tt\d+', id)
    if not imdb:
        return respond_with({'streams': []})
    try:
        info = lookup(kind, id)
    except TMDBError as e:
        logger.error('stream: %s', e)
        info = None
    known = bool(info) and info['age'] is not None
    return respond_with({'streams': [{
        'name': 'Parents Guide',
        'description': verdict(info),
        'externalUrl': f'stremio:///detail/{kind}/gpg-{imdb.group()}',
    }]}, max_age=3600 if known else 0)


@app.route('/catalog/<any(movie, series):kind>/<id>.json')
@app.route('/catalog/<any(movie, series):kind>/<id>/search=<path:search>.json')
def addon_catalog(kind, id, search=None):
    search = search or request.args.get('query')
    popular = {'movie': 'gpg_movies_catalog', 'series': 'gpg_series_catalog'}[kind]
    if id == popular:
        search = None
    elif id != f'gpg_search_{kind}' or not search:
        return respond_with({'metas': []})
    try:
        metas = build_catalog(kind, search)
    except TMDBError as e:
        logger.error('catalog: %s', e)
        metas = []
    return respond_with({'metas': metas}, max_age=3600 if metas else 0)


@app.errorhandler(404)
def not_found(error):
    return respond_with({'error': 'Not found'}, 404)


@app.errorhandler(500)
def server_error(error):
    return respond_with({'error': 'Internal server error'}, 500)


if __name__ == '__main__':
    app.run()
