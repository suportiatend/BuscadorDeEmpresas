"""
Aplicativo local para consultar as empresas novas.
Uso: py app.py   (abre o navegador em http://127.0.0.1:8765)
"""
import contextlib, csv, io, json, os, re, sqlite3, sys, threading, unicodedata, urllib.parse, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

AQUI = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(AQUI, 'config.json'), encoding='utf-8'))
DB = os.path.join(AQUI, CFG.get('pasta_dados') or 'dados', 'empresas.db')
CONTATOS = os.path.join(AQUI, CFG.get('pasta_dados') or 'dados', 'contatos.db')
PORTA = 8765
TRAVA = threading.Lock()


def contatos_db():
    os.makedirs(os.path.dirname(CONTATOS), exist_ok=True)
    c = sqlite3.connect(CONTATOS)
    c.execute('CREATE TABLE IF NOT EXISTS contato (cnpj TEXT PRIMARY KEY, quando TEXT)')
    # CRM: guarda uma cópia dos dados da empresa, para o lead continuar no CRM
    # mesmo quando sair da janela de meses da base da Receita.
    c.execute('''CREATE TABLE IF NOT EXISTS crm (
        cnpj TEXT PRIMARY KEY, etapa TEXT, observacao TEXT, retorno TEXT,
        criado_em TEXT, atualizado_em TEXT, dados TEXT)''')
    return c


ETAPAS = ['interessado', 'negociando', 'fechado', 'perdido']


def crm_listar(cnpjs=None):
    with TRAVA, contextlib.closing(contatos_db()) as c:
        sql = 'SELECT cnpj, etapa, observacao, retorno, criado_em, atualizado_em, dados FROM crm'
        args = []
        if cnpjs is not None:
            cnpjs = list(cnpjs)
            if not cnpjs:
                return {}
            sql += f' WHERE cnpj IN ({",".join("?" * len(cnpjs))})'
            args = cnpjs
        out = {}
        for r in c.execute(sql, args):
            out[r[0]] = {'cnpj_raw': r[0], 'etapa': r[1], 'observacao': r[2] or '', 'retorno': r[3] or '',
                         'criado_em': r[4], 'atualizado_em': r[5], 'dados': json.loads(r[6] or '{}')}
        return out


def crm_salvar(d):
    import datetime
    cnpj = re.sub(r'[^0-9A-Za-z]', '', str(d.get('cnpj', ''))).upper()
    if not cnpj:
        raise ValueError('cnpj vazio')
    agora = datetime.datetime.now().strftime('%d/%m/%Y %H:%M')
    with TRAVA, contextlib.closing(contatos_db()) as c:
        if d.get('etapa') == 'remover':
            c.execute('DELETE FROM crm WHERE cnpj = ?', (cnpj,))
            c.commit()
            return None
        r = c.execute('SELECT etapa, observacao, retorno, criado_em, dados FROM crm WHERE cnpj = ?', (cnpj,)).fetchone()
        atual = {'etapa': 'interessado', 'observacao': '', 'retorno': '', 'criado_em': agora, 'dados': '{}'}
        if r:
            atual = dict(zip(['etapa', 'observacao', 'retorno', 'criado_em', 'dados'], r))
        etapa = d.get('etapa') or atual['etapa']
        if etapa not in ETAPAS:
            raise ValueError('etapa inválida')
        obs = d['observacao'] if 'observacao' in d else atual['observacao']
        ret = d['retorno'] if 'retorno' in d else atual['retorno']
        dados = json.dumps(d['dados'], ensure_ascii=False) if d.get('dados') else atual['dados']
        c.execute('INSERT OR REPLACE INTO crm VALUES (?,?,?,?,?,?,?)',
                  (cnpj, etapa, obs, ret, atual['criado_em'], agora, dados))
        c.commit()
    return crm_listar([cnpj])[cnpj]


def contatados(cnpjs=None):
    with TRAVA, contextlib.closing(contatos_db()) as c:
        if cnpjs is None:
            return dict(c.execute('SELECT cnpj, quando FROM contato'))
        cnpjs = list(cnpjs)
        if not cnpjs:
            return {}
        return dict(c.execute(f'SELECT cnpj, quando FROM contato WHERE cnpj IN ({",".join("?" * len(cnpjs))})', cnpjs))


def numero_whatsapp(tel):
    """'(11) 987654321' -> ('5511987654321', True se celular)."""
    m = re.match(r'\((\d*)\)\s*(\d+)', tel or '')
    if not m:
        return None, False
    ddd, num = m.group(1).lstrip('0')[-2:], m.group(2)
    if len(ddd) != 2 or len(num) < 8:
        return None, False
    if len(num) == 8 and num[0] in '6789':
        num = '9' + num  # celular no formato antigo, sem o 9
    return '55' + ddd + num, len(num) == 9 and num[0] == '9'

SITUACAO = {'01': 'Nula', '02': 'Ativa', '03': 'Suspensa', '04': 'Inapta', '08': 'Baixada'}
PORTE = {'00': 'Não informado', '01': 'Microempresa', '03': 'Pequeno porte', '05': 'Demais'}


def normalizar(t):
    t = unicodedata.normalize('NFKD', t or '')
    return ''.join(c for c in t if not unicodedata.combining(c)).lower()


def conectar():
    c = sqlite3.connect(f'file:{DB}?mode=ro', uri=True)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA mmap_size = 4000000000')   # lê o banco direto da memória: buscas bem mais rápidas
    c.execute('PRAGMA cache_size = -200000')
    return c


def fmt_cnpj(c):
    return f'{c[:2]}.{c[2:5]}.{c[5:8]}/{c[8:12]}-{c[12:]}' if len(c) == 14 else c


def fmt_data(d):
    return f'{d[6:]}/{d[4:6]}/{d[:4]}' if len(d or '') == 8 else ''


def montar_filtro(p, c):
    """Converte os parâmetros da tela em cláusula WHERE."""
    g = lambda k: (p.get(k) or [''])[0].strip()
    onde, args = [], []
    if g('uf'):
        onde.append('e.uf = ?'); args.append(g('uf').upper())
    muns = [m for m in g('municipio').split(',') if m]
    if muns:
        onde.append(f'e.municipio IN ({",".join("?" * len(muns))})'); args += muns
    if g('de'):
        onde.append('e.data_inicio >= ?'); args.append(g('de').replace('-', ''))
    if g('ate'):
        onde.append('e.data_inicio <= ?'); args.append(g('ate').replace('-', ''))
    sit = g('situacao') if 'situacao' in p else '02'
    if sit:
        onde.append('e.situacao = ?'); args.append(sit)
    if g('mei') == 'sem':
        onde.append("e.mei <> 'S'")
    elif g('mei') == 'so':
        onde.append("e.mei = 'S'")
    if g('matriz') == '1':
        onde.append('e.matriz = 1')
    if g('porte'):
        onde.append('e.porte = ?'); args.append(g('porte'))
    if g('telefone') == '1':
        onde.append("e.telefone1 <> ''")
    if g('email') == '1':
        onde.append("e.email <> ''")
    if g('celular') == '1':  # número começa com 6-9 depois do "(DD) " = celular
        onde.append("(substr(e.telefone1, instr(e.telefone1, ') ') + 2, 1) IN ('6','7','8','9') OR "
                    "substr(e.telefone2, instr(e.telefone2, ') ') + 2, 1) IN ('6','7','8','9'))")
    if g('ocultar_contatados') == '1':
        ja = list(contatados())
        if ja:
            onde.append(f'e.cnpj NOT IN ({",".join("?" * len(ja))})'); args += ja
    if g('q'):
        onde.append('(e.razao LIKE ? OR e.fantasia LIKE ? OR e.cnpj LIKE ?)')
        t = '%' + g('q').upper() + '%'
        args += [t, t, '%' + re.sub(r'[^0-9A-Za-z]', '', g('q')).upper() + '%']

    # Segmento: códigos CNAE exatos, prefixos (grupos) e textos livres
    codigos = {x for x in g('cnaes').split(',') if x}
    for texto in [t for t in g('segmento').split('|') if t.strip()]:
        palavras = normalizar(texto).split()
        sql = 'SELECT codigo FROM cnae WHERE ' + ' AND '.join(['busca LIKE ?'] * len(palavras))
        codigos |= {r[0] for r in c.execute(sql, ['%' + w + '%' for w in palavras])}
    prefixos = [x for x in g('prefixos').split(',') if x]
    if codigos or prefixos or g('segmento'):
        colunas = ['e.cnae'] + (["(',' || e.cnaes_sec || ',')"] if g('secundario') == '1' else [])
        ou = []
        for col in colunas:
            if codigos:
                if col == 'e.cnae':
                    ou.append(f'e.cnae IN ({",".join("?" * len(codigos))})'); args += sorted(codigos)
                else:
                    for cod in sorted(codigos):
                        ou.append(f'{col} LIKE ?'); args.append(f'%,{cod},%')
            for pre in prefixos:
                ou.append(f'{col} LIKE ?'); args.append(('%,' if col != 'e.cnae' else '') + pre + '%')
        onde.append('(' + (' OR '.join(ou) or '0') + ')')
    return ('WHERE ' + ' AND '.join(onde)) if onde else '', args


BASE_SQL = """
FROM estab e
LEFT JOIN empresa emp ON emp.basico = e.basico
LEFT JOIN simples s ON s.basico = e.basico
LEFT JOIN cnae cn ON cn.codigo = e.cnae
LEFT JOIN municipio m ON m.codigo = e.municipio
LEFT JOIN natureza n ON n.codigo = emp.natureza
"""
CAMPOS = """e.cnpj, e.matriz, emp.razao, e.fantasia, e.situacao, e.data_inicio, e.cnae, cn.descricao AS cnae_desc,
e.endereco, e.bairro, e.cep, e.uf, m.nome AS cidade, e.telefone1, e.telefone2, e.email,
emp.porte, emp.capital, n.descricao AS natureza, e.mei, s.simples"""


def linha(r, contato=None):
    wa1, cel1 = numero_whatsapp(r['telefone1'])
    wa2, cel2 = numero_whatsapp(r['telefone2'])
    return {
        'cnpj_raw': r['cnpj'], 'contatado_em': contato or '',
        'wa1': wa1, 'cel1': cel1, 'wa2': wa2 if wa2 != wa1 else None, 'cel2': cel2,
        'cnpj': fmt_cnpj(r['cnpj']), 'tipo': 'Matriz' if r['matriz'] else 'Filial',
        'razao': r['razao'] or '', 'fantasia': r['fantasia'] or '',
        'situacao': SITUACAO.get(r['situacao'], r['situacao']), 'abertura': fmt_data(r['data_inicio']),
        'cnae': r['cnae'], 'cnae_desc': r['cnae_desc'] or '', 'endereco': r['endereco'] or '',
        'bairro': r['bairro'] or '', 'cep': r['cep'] or '', 'cidade': r['cidade'] or '', 'uf': r['uf'],
        'telefone': r['telefone1'] or '', 'telefone2': r['telefone2'] or '', 'email': r['email'] or '',
        'porte': PORTE.get(r['porte'] or '', ''), 'capital': r['capital'],
        'natureza': r['natureza'] or '', 'mei': 'Sim' if r['mei'] == 'S' else 'Não',
        'simples': 'Sim' if r['simples'] == 'S' else 'Não',
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def enviar(self, corpo, tipo='application/json; charset=utf-8', extra=None):
        if isinstance(corpo, (dict, list)):
            corpo = json.dumps(corpo, ensure_ascii=False)
        if isinstance(corpo, str):
            corpo = corpo.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', tipo)
        self.send_header('Content-Length', str(len(corpo)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(corpo)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        p = urllib.parse.parse_qs(u.query, keep_blank_values=True)
        try:
            if u.path == '/':
                return self.enviar(open(os.path.join(AQUI, 'index.html'), encoding='utf-8').read(), 'text/html; charset=utf-8')
            if u.path == '/logo.jpg':
                return self.enviar(open(os.path.join(AQUI, 'logo.jpg'), 'rb').read(), 'image/jpeg',
                                   {'Cache-Control': 'max-age=3600'})
            if u.path == '/api/crm':
                lista = list(crm_listar().values())
                ja = contatados(x['cnpj_raw'] for x in lista)
                for x in lista:
                    x['contatado_em'] = ja.get(x['cnpj_raw'], '')
                return self.enviar(lista)
            if u.path == '/api/crm/exportar':
                nomes = {'interessado': 'Interessado', 'negociando': 'Negociando', 'fechado': 'Cliente fechado', 'perdido': 'Sem interesse'}
                buf = io.StringIO()
                w = csv.writer(buf, delimiter=';')
                w.writerow(['Etapa', 'CNPJ', 'Razão social', 'Nome fantasia', 'Cidade', 'UF', 'Telefone', 'Telefone 2', 'E-mail',
                            'Atividade', 'Abertura', 'Observação', 'Retornar em', 'Entrou no CRM', 'Última alteração'])
                for x in sorted(crm_listar().values(), key=lambda x: ETAPAS.index(x['etapa'])):
                    dd = x['dados']
                    ret = x['retorno']
                    w.writerow([nomes.get(x['etapa'], x['etapa']), dd.get('cnpj', x['cnpj_raw']), dd.get('razao', ''), dd.get('fantasia', ''),
                                dd.get('cidade', ''), dd.get('uf', ''), dd.get('telefone', ''), dd.get('telefone2', ''), dd.get('email', ''),
                                dd.get('cnae_desc', ''), dd.get('abertura', ''), x['observacao'],
                                f'{ret[8:10]}/{ret[5:7]}/{ret[:4]}' if len(ret) == 10 else '', x['criado_em'], x['atualizado_em']])
                return self.enviar('﻿' + buf.getvalue(), 'text/csv; charset=utf-8',
                                   {'Content-Disposition': 'attachment; filename="crm-suporti.csv"'})
            if not os.path.exists(DB):
                return self.enviar({'erro': 'sem_dados'})
            with contextlib.closing(conectar()) as c:
                if u.path == '/api/meta':
                    meta = dict(c.execute('SELECT chave, valor FROM meta').fetchall())
                    meta['ufs'] = [r[0] for r in c.execute('SELECT DISTINCT uf FROM estab ORDER BY uf')]
                    meta['total'] = c.execute('SELECT COUNT(*) FROM estab').fetchone()[0]
                    return self.enviar(meta)
                if u.path == '/api/municipios':
                    uf = (p.get('uf') or [''])[0]
                    rows = c.execute('SELECT e.municipio, m.nome, COUNT(*) FROM estab e LEFT JOIN municipio m ON m.codigo=e.municipio '
                                     'WHERE e.uf=? GROUP BY e.municipio ORDER BY m.nome', [uf]).fetchall()
                    return self.enviar([{'codigo': r[0], 'nome': r[1] or r[0], 'qtd': r[2]} for r in rows])
                if u.path == '/api/cnaes':
                    q = normalizar((p.get('q') or [''])[0]).split()
                    if not q:
                        return self.enviar([])
                    sql = 'SELECT codigo, descricao FROM cnae WHERE ' + ' AND '.join(['(busca LIKE ? OR codigo LIKE ?)'] * len(q)) + ' ORDER BY codigo LIMIT 30'
                    args = [a for w in q for a in ('%' + w + '%', re.sub(r'\D', '', w) + '%' if re.sub(r'\D', '', w) else '#')]
                    return self.enviar([{'codigo': r[0], 'descricao': r[1]} for r in c.execute(sql, args)])
                if u.path == '/api/busca':
                    onde, args = montar_filtro(p, c)
                    pag = max(1, int((p.get('pagina') or ['1'])[0]))
                    total = c.execute(f'SELECT COUNT(*) FROM estab e {onde}', args).fetchone()[0]
                    # primeiro pega só os 100 CNPJs da página (rápido, usa o índice de data), depois completa os dados
                    # com filtro de local/segmento/nome é mais rápido filtrar primeiro e ordenar depois ("+" desliga o índice de data)
                    seletivo = any((p.get(k) or [''])[0] for k in ('uf', 'municipio', 'cnaes', 'segmento', 'prefixos', 'q'))
                    ordem = '+e.data_inicio' if seletivo else 'e.data_inicio'
                    ids = [r[0] for r in c.execute(f'SELECT e.cnpj FROM estab e {onde} ORDER BY {ordem} DESC LIMIT 100 OFFSET ?',
                                                   args + [(pag - 1) * 100])]
                    rows = c.execute(f'SELECT {CAMPOS} {BASE_SQL} WHERE e.cnpj IN ({",".join("?" * len(ids)) or "NULL"}) '
                                     'ORDER BY e.data_inicio DESC, emp.razao', ids).fetchall()
                    feitos = contatados(r['cnpj'] for r in rows)
                    crm = crm_listar(r['cnpj'] for r in rows)
                    itens = []
                    for r in rows:
                        d = linha(r, feitos.get(r['cnpj']))
                        d['crm_etapa'] = crm.get(r['cnpj'], {}).get('etapa', '')
                        itens.append(d)
                    return self.enviar({'total': total, 'pagina': pag, 'itens': itens})
                if u.path == '/api/exportar':
                    onde, args = montar_filtro(p, c)
                    rows = c.execute(f'SELECT {CAMPOS} FROM (SELECT * FROM estab e {onde} ORDER BY e.data_inicio DESC LIMIT 500000) e '
                                     + BASE_SQL.split('FROM estab e', 1)[1] + ' ORDER BY e.data_inicio DESC, emp.razao', args)
                    cab = ['CNPJ', 'Tipo', 'Razão social', 'Nome fantasia', 'Situação', 'Abertura', 'CNAE', 'Atividade',
                           'Endereço', 'Bairro', 'CEP', 'Cidade', 'UF', 'Telefone', 'Telefone 2', 'E-mail',
                           'Porte', 'Capital social', 'Natureza jurídica', 'MEI', 'Simples', 'WhatsApp', 'Contatado em']
                    chaves = ['cnpj', 'tipo', 'razao', 'fantasia', 'situacao', 'abertura', 'cnae', 'cnae_desc', 'endereco',
                              'bairro', 'cep', 'cidade', 'uf', 'telefone', 'telefone2', 'email', 'porte', 'capital',
                              'natureza', 'mei', 'simples', 'whatsapp', 'contatado_em']
                    feitos = contatados()
                    buf = io.StringIO()
                    w = csv.writer(buf, delimiter=';')
                    w.writerow(cab)
                    for r in rows:
                        d = linha(r, feitos.get(r['cnpj']))
                        d['whatsapp'] = 'https://wa.me/' + d['wa1'] if d['wa1'] and d['cel1'] else (
                            'https://wa.me/' + d['wa2'] if d['wa2'] and d['cel2'] else '')
                        if d['capital'] is not None:
                            d['capital'] = f"{d['capital']:.2f}".replace('.', ',')
                        w.writerow([d[k] for k in chaves])
                    return self.enviar('﻿' + buf.getvalue(), 'text/csv; charset=utf-8',
                                       {'Content-Disposition': 'attachment; filename="novas-empresas.csv"'})
            self.send_error(404)
        except Exception as e:
            self.enviar({'erro': str(e)})

    def do_POST(self):
        """Marca/desmarca empresa como contatada. Corpo: {"cnpj": "...", "marcar": true}"""
        try:
            caminho = urllib.parse.urlparse(self.path).path
            d = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)) or b'{}')
            if caminho == '/api/crm':
                return self.enviar({'ok': True, 'item': crm_salvar(d)})
            if caminho != '/api/contato':
                return self.send_error(404)
            cnpj = re.sub(r'[^0-9A-Za-z]', '', str(d.get('cnpj', ''))).upper()
            if not cnpj:
                return self.enviar({'erro': 'cnpj vazio'})
            import datetime
            quando = datetime.datetime.now().strftime('%d/%m/%Y %H:%M')
            with TRAVA, contextlib.closing(contatos_db()) as c:
                if d.get('marcar', True):
                    c.execute('INSERT OR REPLACE INTO contato VALUES (?, ?)', (cnpj, quando))
                else:
                    c.execute('DELETE FROM contato WHERE cnpj = ?', (cnpj,))
                c.commit()
            self.enviar({'ok': True, 'quando': quando if d.get('marcar', True) else ''})
        except Exception as e:
            self.enviar({'erro': str(e)})


if __name__ == '__main__':
    srv = ThreadingHTTPServer(('127.0.0.1', PORTA), Handler)
    url = f'http://127.0.0.1:{PORTA}'
    print(f'Aplicativo rodando em {url}  (feche esta janela para encerrar)')
    if '--sem-navegador' not in sys.argv:
        threading.Timer(1, lambda: webbrowser.open(url)).start()
    srv.serve_forever()
