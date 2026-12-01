"""
Baixa a base pública de CNPJ da Receita Federal e guarda só as empresas
abertas nos últimos N meses (e nas UFs escolhidas) em um banco SQLite local.

Uso:
    py atualizar.py            -> atualiza com o mês mais recente publicado
    py atualizar.py --forcar   -> reimporta mesmo se o mês já foi importado
    py atualizar.py --teste    -> processa só 1 arquivo de cada tipo (rápido, para testar)

Configuração em config.json:
    "ufs":   ["SP", "MG"]  -> lista de UFs a guardar ([] = Brasil inteiro)
    "meses": 6             -> guardar empresas abertas nos últimos 6 meses
"""
import base64, csv, datetime as dt, io, json, os, re, sqlite3, sys, time, unicodedata, urllib.request, zipfile

AQUI = os.path.dirname(os.path.abspath(__file__))
BASE = 'https://arquivos.receitafederal.gov.br/public.php/webdav/Dados/Cadastros/CNPJ/'
TOKEN = 'gn672Ad4CF8N6TK'  # compartilhamento público da Receita (sem senha)
AUTH = 'Basic ' + base64.b64encode(f'{TOKEN}:'.encode()).decode()
csv.field_size_limit(10_000_000)


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


def normalizar(t):
    t = unicodedata.normalize('NFKD', t or '')
    return ''.join(c for c in t if not unicodedata.combining(c)).lower()


def requisicao(url, metodo='GET', headers=None):
    h = {'Authorization': AUTH, 'User-Agent': 'novas-empresas/1.0'}
    h.update(headers or {})
    return urllib.request.urlopen(urllib.request.Request(url, method=metodo, headers=h), timeout=120)


def listar(caminho=''):
    corpo = requisicao(BASE + caminho, 'PROPFIND', {'Depth': '1'}).read().decode('utf-8', 'replace')
    itens = []
    for bloco in re.findall(r'<d:response>(.*?)</d:response>', corpo, re.S):
        href = re.search(r'<d:href>([^<]+)</d:href>', bloco).group(1)
        tam = re.search(r'<d:getcontentlength>(\d+)</d:getcontentlength>', bloco)
        nome = href.rstrip('/').split('/')[-1]
        itens.append((nome, int(tam.group(1)) if tam else None))
    return itens[1:]


def mes_mais_recente():
    meses = sorted(n for n, t in listar() if re.fullmatch(r'\d{4}-\d{2}', n))
    for mes in reversed(meses):
        nomes = {n for n, _ in listar(mes + '/')}
        if {'Estabelecimentos9.zip', 'Empresas9.zip', 'Cnaes.zip', 'Municipios.zip'} <= nomes:
            return mes, nomes
    raise SystemExit('Nenhum mês completo encontrado no site da Receita.')


def baixar(mes, nome, destino):
    url = BASE + f'{mes}/{nome}'
    for tentativa in range(1, 6):
        try:
            ja = os.path.getsize(destino) if os.path.exists(destino) else 0
            resp = requisicao(url, headers={'Range': f'bytes={ja}-'} if ja else None)
            total = int(resp.headers.get('Content-Length') or 0) + (ja if resp.status == 206 else 0)
            modo = 'ab' if resp.status == 206 else 'wb'
            feito = ja if resp.status == 206 else 0
            ultimo = 0
            with open(destino, modo) as f:
                while True:
                    bloco = resp.read(1 << 20)
                    if not bloco:
                        break
                    f.write(bloco)
                    feito += len(bloco)
                    if time.time() - ultimo > 5:
                        ultimo = time.time()
                        pct = f'{feito * 100 / total:.0f}%' if total else ''
                        log(f'  baixando {nome}: {feito / 1e6:,.0f} MB {pct}')
            if total and feito < total:
                raise IOError('download incompleto')
            return
        except Exception as e:
            if getattr(e, 'code', None) == 416:  # já estava completo
                return
            log(f'  erro no download ({e}); tentativa {tentativa}/5')
            time.sleep(5 * tentativa)
    raise SystemExit(f'Não foi possível baixar {nome}.')


def linhas_zip(caminho):
    with zipfile.ZipFile(caminho) as z:
        for interno in z.namelist():
            with z.open(interno) as bruto:
                texto = io.TextIOWrapper(bruto, encoding='latin-1', newline='')
                yield from csv.reader(texto, delimiter=';', quotechar='"')


def processar(mes, nome, tmp, func):
    caminho = os.path.join(tmp, nome)
    baixar(mes, nome, caminho)
    log(f'  lendo {nome}...')
    func(linhas_zip(caminho))
    os.remove(caminho)


ESQUEMA = """
CREATE TABLE estab (
  cnpj TEXT PRIMARY KEY, basico TEXT, matriz INTEGER, fantasia TEXT, situacao TEXT,
  data_inicio TEXT, cnae TEXT, cnaes_sec TEXT, endereco TEXT, bairro TEXT, cep TEXT,
  uf TEXT, municipio TEXT, telefone1 TEXT, telefone2 TEXT, email TEXT
);
CREATE TABLE empresa (basico TEXT PRIMARY KEY, razao TEXT, natureza TEXT, capital REAL, porte TEXT);
CREATE TABLE simples (basico TEXT PRIMARY KEY, simples TEXT, mei TEXT);
CREATE TABLE cnae (codigo TEXT PRIMARY KEY, descricao TEXT, busca TEXT);
CREATE TABLE municipio (codigo TEXT PRIMARY KEY, nome TEXT);
CREATE TABLE natureza (codigo TEXT PRIMARY KEY, descricao TEXT);
CREATE TABLE meta (chave TEXT PRIMARY KEY, valor TEXT);
"""
MEI_PELO_NOME = """
-- MEI recém-aberto ainda pode não constar na tabela do Simples; o nome do MEI começa com o CNPJ ("12.345.678 FULANO")
UPDATE estab SET mei = 'S' WHERE mei <> 'S' AND razao GLOB '[0-9][0-9].[0-9][0-9][0-9].[0-9][0-9][0-9] *';
"""
DESNORMALIZAR = """
ALTER TABLE estab ADD COLUMN razao TEXT;
ALTER TABLE estab ADD COLUMN porte TEXT;
ALTER TABLE estab ADD COLUMN mei TEXT;
UPDATE estab SET
  razao = (SELECT razao FROM empresa WHERE empresa.basico = estab.basico),
  porte = (SELECT porte FROM empresa WHERE empresa.basico = estab.basico),
  mei   = COALESCE((SELECT mei FROM simples WHERE simples.basico = estab.basico), 'N');
""" + MEI_PELO_NOME
INDICES = """
CREATE INDEX ix_local ON estab(uf, municipio);
CREATE INDEX ix_data ON estab(data_inicio);
CREATE INDEX ix_cnae ON estab(cnae);
CREATE INDEX ix_basico ON estab(basico);
ANALYZE;
"""


def fone(ddd, num):
    ddd, num = (ddd or '').strip(), (num or '').strip()
    return f'({ddd}) {num}' if num else ''


def main():
    args = set(sys.argv[1:])
    if '--migrar' in args:  # aplica a otimização num banco já importado
        db = sqlite3.connect(os.path.join(AQUI, 'dados', 'empresas.db'))
        log('Otimizando banco existente...')
        if 'mei' not in [r[1] for r in db.execute('PRAGMA table_info(estab)')]:
            db.executescript(DESNORMALIZAR + 'ANALYZE;')
        else:
            db.executescript(MEI_PELO_NOME)
        db.commit()
        db.close()
        log('Pronto.')
        return
    cfg =json.load(open(os.path.join(AQUI, 'config.json'), encoding='utf-8'))
    ufs = {u.upper() for u in cfg.get('ufs') or []}
    meses = int(cfg.get('meses') or 6)
    pasta = os.path.join(AQUI, cfg.get('pasta_dados') or 'dados')
    os.makedirs(pasta, exist_ok=True)
    final = os.path.join(pasta, 'empresas.db')

    log('Procurando o mês mais recente no site da Receita...')
    mes, nomes = mes_mais_recente()
    log(f'Mês de referência: {mes}')

    if os.path.exists(final) and '--forcar' not in args and '--teste' not in args:
        c = sqlite3.connect(final)
        try:
            r = c.execute("SELECT valor FROM meta WHERE chave='mes'").fetchone()
        except sqlite3.Error:
            r = None
        c.close()
        if r and r[0] == mes:
            log('Os dados já estão atualizados com esse mês. Nada a fazer (use --forcar para reimportar).')
            return

    hoje = dt.date.today()
    a, m = divmod(hoje.year * 12 + hoje.month - 1 - (meses - 1), 12)
    corte = f'{a:04d}{m + 1:02d}01'
    log(f'Guardando empresas abertas a partir de {corte[6:]}/{corte[4:6]}/{corte[:4]}'
        f' em {", ".join(sorted(ufs)) if ufs else "todo o Brasil"}')

    novo = final + '.novo'
    if os.path.exists(novo):
        os.remove(novo)
    db = sqlite3.connect(novo)
    db.executescript('PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;' + ESQUEMA)
    tmp = os.path.join(pasta, 'tmp')
    os.makedirs(tmp, exist_ok=True)

    # Tabelas auxiliares
    def tab_cnae(rows):
        db.executemany('INSERT OR REPLACE INTO cnae VALUES (?,?,?)', ((r[0], r[1], normalizar(r[1])) for r in rows if len(r) >= 2))
    def tab_mun(rows):
        db.executemany('INSERT OR REPLACE INTO municipio VALUES (?,?)', ((r[0], r[1].title()) for r in rows if len(r) >= 2))
    def tab_nat(rows):
        db.executemany('INSERT OR REPLACE INTO natureza VALUES (?,?)', ((r[0], r[1]) for r in rows if len(r) >= 2))
    processar(mes, 'Cnaes.zip', tmp, tab_cnae)
    processar(mes, 'Municipios.zip', tmp, tab_mun)
    processar(mes, 'Naturezas.zip', tmp, tab_nat)

    teste = '--teste' in args
    partes = [1] if teste else range(10)  # no teste usa a parte 1 (a 0 é a maior, ~2 GB)
    basicos = set()

    def tab_estab(rows):
        lote = []
        for r in rows:
            if len(r) < 28 or r[10] < corte or (ufs and r[19] not in ufs):
                continue
            basicos.add(r[0])
            end = ' '.join(x for x in (r[13], r[14]) if x).strip()
            if r[15]:
                end += ', ' + r[15]
            if r[16]:
                end += ' - ' + r[16]
            lote.append((r[0] + r[1] + r[2], r[0], 1 if r[3] == '1' else 0, r[4], r[5], r[10], r[11], r[12],
                         end, r[17], r[18], r[19], r[20], fone(r[21], r[22]), fone(r[23], r[24]), r[27].lower()))
            if len(lote) >= 50000:
                db.executemany('INSERT OR REPLACE INTO estab VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', lote)
                lote.clear()
        db.executemany('INSERT OR REPLACE INTO estab VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', lote)
        log(f'  total até agora: {len(basicos):,} empresas')

    for i in partes:
        processar(mes, f'Estabelecimentos{i}.zip', tmp, tab_estab)

    def tab_emp(rows):
        lote = []
        for r in rows:
            if len(r) >= 6 and r[0] in basicos:
                try:
                    cap = float(r[4].replace('.', '').replace(',', '.'))
                except ValueError:
                    cap = None
                lote.append((r[0], r[1], r[2], cap, r[5]))
        db.executemany('INSERT OR REPLACE INTO empresa VALUES (?,?,?,?,?)', lote)

    for i in partes:
        processar(mes, f'Empresas{i}.zip', tmp, tab_emp)

    if 'Simples.zip' in nomes:
        def tab_simples(rows):
            db.executemany('INSERT OR REPLACE INTO simples VALUES (?,?,?)',
                           ((r[0], r[1], r[4]) for r in rows if len(r) >= 5 and r[0] in basicos))
        processar(mes, 'Simples.zip', tmp, tab_simples)

    log('Organizando os dados para buscas rápidas...')
    db.executescript(DESNORMALIZAR)
    log('Criando índices...')
    db.executemany('INSERT OR REPLACE INTO meta VALUES (?,?)', [
        ('mes', mes + (' (TESTE)' if teste else '')), ('corte', corte), ('ufs', ','.join(sorted(ufs))),
        ('atualizado_em', dt.datetime.now().strftime('%d/%m/%Y %H:%M'))])
    db.executescript(INDICES)
    total = db.execute('SELECT COUNT(*) FROM estab').fetchone()[0]
    db.commit()
    db.close()
    for tentativa in range(30):  # o aplicativo pode estar com o banco aberto por um instante
        try:
            os.replace(novo, final)
            break
        except PermissionError:
            time.sleep(2)
    else:
        raise SystemExit(f'Não consegui substituir {final}. Feche o aplicativo e renomeie {novo} para empresas.db.')
    try:
        os.rmdir(tmp)
    except OSError:
        pass
    log(f'Pronto! {total:,} estabelecimentos guardados em {final}')


if __name__ == '__main__':
    main()
