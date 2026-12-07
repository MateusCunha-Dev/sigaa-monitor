"""
Monitor de notas do SIGAA (CEFET-MG) — versão "turma por turma".

Roda UMA vez e sai (quem agenda é o GitHub Actions / cron):
  1. faz login com Playwright (Chromium headless);
  2. no Portal do Discente, lê a lista "Turmas do Semestre" (período atual);
  3. para cada disciplina: entra na turma virtual > Alunos > Ver Notas
     e lê TODAS as sub-notas (ex.: "Unid. 1 / P01 = 8,7"), mesmo que a
     unidade ainda não esteja completa;
  4. compara célula a célula com a execução anterior
     (só HASHES ficam salvos, nunca as notas);
  5. se apareceu/mudou alguma nota, avisa (Telegram / e-mail / WhatsApp).

Variáveis de ambiente (no GitHub: Settings > Secrets and variables > Actions):
  SIGAA_USER, SIGAA_PASS                 -> obrigatórias
  TELEGRAM_TOKEN, TELEGRAM_CHAT_ID       -> opcional (recomendado)
  SMTP_USER, SMTP_PASS, EMAIL_TO         -> opcional (Gmail + senha de app)
  CALLMEBOT_PHONE, CALLMEBOT_APIKEY      -> opcional (WhatsApp via CallMeBot)
  HEADLESS=0                             -> abre o navegador visível (teste local)
  IGNORAR_COLUNAS="Faltas"               -> colunas que NÃO geram aviso (separe por vírgula)
"""

import hashlib
import json
import os
import re
import smtplib
import sys
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

import requests
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

BASE = os.getenv("SIGAA_BASE", "https://sig.cefetmg.br/sigaa")
PORTAL = f"{BASE}/portais/discente/discente.jsf"
USER = os.environ.get("SIGAA_USER", "")
PASS = os.environ.get("SIGAA_PASS", "")
HEADLESS = os.getenv("HEADLESS", "1") != "0"
IGNORAR = {c.strip().lower() for c in os.getenv("IGNORAR_COLUNAS", "Faltas").split(",") if c.strip()}

STATE_FILE = Path(os.getenv("STATE_FILE", "estado/notas.json"))
DEBUG_DIR = Path("debug")
AVISAR_APOS_FALHAS = 2   # só avisa de erro depois de N falhas seguidas
VERSAO_ESTADO = 3        # muda quando o formato do estado muda -> refaz a base sem alarme
VAZIOS = {"", "--", "-"}


# --------------------------------------------------------------------------- #
# Notificações
# --------------------------------------------------------------------------- #
def notificar(texto: str) -> None:
    texto = texto[:3900]  # limite do Telegram é 4096 caracteres
    canais = 0

    tok, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if tok and chat:
        r = requests.post(
            f"https://api.telegram.org/bot{tok}/sendMessage",
            data={"chat_id": chat, "text": texto},
            timeout=20,
        )
        r.raise_for_status()
        canais += 1

    if os.getenv("SMTP_USER") and os.getenv("SMTP_PASS"):
        msg = EmailMessage()
        msg["Subject"] = "SIGAA: atualização de notas"
        msg["From"] = os.environ["SMTP_USER"]
        msg["To"] = os.getenv("EMAIL_TO", os.environ["SMTP_USER"])
        msg.set_content(texto)
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
            s.send_message(msg)
        canais += 1

    if os.getenv("CALLMEBOT_PHONE") and os.getenv("CALLMEBOT_APIKEY"):
        requests.get(
            "https://api.callmebot.com/whatsapp.php",
            params={
                "phone": os.environ["CALLMEBOT_PHONE"],
                "text": texto,
                "apikey": os.environ["CALLMEBOT_APIKEY"],
            },
            timeout=20,
        )
        canais += 1

    print(f"[notificar] enviado para {canais} canal(is)")


# --------------------------------------------------------------------------- #
# Estado (apenas hashes -> o repositório nunca guarda suas notas em texto)
#   {"versao": 3, "periodo": "2026.2",
#    "disciplinas": {"CIÊNCIA DE DADOS II": ["hash", ...], ...}, ...}
# --------------------------------------------------------------------------- #
def carregar_estado() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def salvar_estado(estado: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(estado, indent=1, ensure_ascii=False), encoding="utf-8")


def h(texto: str) -> str:
    return hashlib.sha256(texto.encode("utf-8")).hexdigest()[:20]


# --------------------------------------------------------------------------- #
# JavaScript executado dentro das páginas do SIGAA
# --------------------------------------------------------------------------- #
# Portal do Discente: período atual + nomes das disciplinas em "Turmas do Semestre"
JS_TURMAS = r"""
() => {
  const limpa = s => (s || '').trim().replace(/\s+/g, ' ');
  const tabs = Array.from(document.querySelectorAll('table'))
    .filter(t => /Componente Curricular/i.test(t.innerText))
    .sort((a, b) => a.innerText.length - b.innerText.length);   // a menor que contém o cabeçalho
  const t = tabs[0];
  if (!t) return null;
  const m = t.innerText.match(/\d{4}\.\d/);
  const nomes = Array.from(t.querySelectorAll('a'))
    .map(a => limpa(a.innerText))
    .filter(n => n.length > 3 && n === n.toUpperCase() && !/[<>]/.test(n) && !/\(\d{4}\.\d\)$/.test(n));
  return { periodo: m ? m[0] : '', nomes: [...new Set(nomes)] };
}
"""

# Turma virtual > Alunos > Ver Notas: monta o nome de cada coluna juntando os
# cabeçalhos empilhados (ex. "Unid. 1 / P01") e lê a linha com a sua matrícula.
JS_NOTAS_TURMA = r"""
() => {
  const limpa = s => (s || '').trim().replace(/\s+/g, ' ');
  const ehDado = r => /\d{8,}/.test(r.innerText);                 // linha com matrícula
  const t = Array.from(document.querySelectorAll('table'))
    .filter(t => !t.querySelector('table') && Array.from(t.rows).some(ehDado))
    .sort((a, b) => b.rows.length - a.rows.length)[0];
  if (!t) return null;

  const rows = Array.from(t.rows);
  const iDado = rows.findIndex(ehDado);
  const cab = rows.slice(0, iDado).filter(r => r.cells.length > 1); // pula títulos de 1 célula

  // expande colspan/rowspan dos cabeçalhos numa grade
  const grade = [];
  cab.forEach((r, ri) => {
    grade[ri] = grade[ri] || [];
    let c = 0;
    for (const cel of r.cells) {
      while (grade[ri][c] !== undefined) c++;
      const txt = limpa(cel.innerText);
      for (let dr = 0; dr < (cel.rowSpan || 1); dr++)
        for (let dc = 0; dc < (cel.colSpan || 1); dc++) {
          grade[ri + dr] = grade[ri + dr] || [];
          grade[ri + dr][c + dc] = txt;
        }
      c += cel.colSpan || 1;
    }
  });
  const ncol = Math.max(0, ...grade.map(g => g.length));
  const colunas = [];
  for (let c = 0; c < ncol; c++) {
    const partes = [];
    for (const g of grade) { const p = g[c]; if (p && partes[partes.length - 1] !== p) partes.push(p); }
    colunas.push(partes.join(' / '));
  }

  // expande colspan da linha de dados
  const valores = [];
  for (const cel of rows[iDado].cells)
    for (let k = 0; k < (cel.colSpan || 1); k++) valores.push(k ? '' : limpa(cel.innerText));

  // se a contagem não bate (ex. "Matrícula Nome" num só cabeçalho), alinha pela direita
  const off = valores.length - colunas.length;
  const pares = [];
  colunas.forEach((col, i) => { if (i + off >= 0) pares.push([col, valores[i + off]]); });
  return pares;
}
"""


# --------------------------------------------------------------------------- #
# Navegação
# --------------------------------------------------------------------------- #
def salvar_debug(page, nome: str) -> None:
    DEBUG_DIR.mkdir(exist_ok=True)
    nome = re.sub(r"[^\w.-]+", "_", nome)[:60]
    try:
        page.screenshot(path=str(DEBUG_DIR / f"{nome}.png"), full_page=True)
        (DEBUG_DIR / f"{nome}.html").write_text(page.content(), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print(f"[debug] não consegui salvar: {e}")


def login(page) -> None:
    page.goto(f"{BASE}/verTelaLogin.do", wait_until="domcontentloaded")
    page.fill("input[name='user.login']", USER)
    page.fill("input[name='user.senha']", PASS)
    page.locator("input[type='submit'][value='Entrar'], button:has-text('Entrar')").first.click()
    page.wait_for_load_state("networkidle")
    if page.locator("input[name='user.senha']").count():
        salvar_debug(page, "login")
        raise RuntimeError("Login não passou (senha errada, captcha ou página mudou).")


def ir_ao_portal(page) -> None:
    page.goto(PORTAL, wait_until="networkidle")


def listar_turmas(page) -> tuple[str, list[str]]:
    ir_ao_portal(page)
    info = page.evaluate(JS_TURMAS)
    if not info or not info["nomes"] or not info["periodo"]:
        salvar_debug(page, "portal")
        raise RuntimeError("Não achei a lista 'Turmas do Semestre' no Portal do Discente.")
    return info["periodo"], info["nomes"]


def notas_da_turma(page, nome: str) -> dict[str, str]:
    """Entra na turma, abre Alunos > Ver Notas e devolve {coluna: valor} preenchidos."""
    ir_ao_portal(page)
    page.get_by_role("link", name=nome, exact=True).first.click()
    page.wait_for_load_state("networkidle")

    ver = page.get_by_text("Ver Notas", exact=True).first
    if not ver.is_visible():
        page.get_by_text("Alunos", exact=True).first.click()   # expande o menu lateral
    abas_antes = len(page.context.pages)
    ver.click()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(800)
    alvo = page.context.pages[-1] if len(page.context.pages) > abas_antes else page  # caso abra popup
    alvo.wait_for_load_state("networkidle")

    pares = alvo.evaluate(JS_NOTAS_TURMA)
    if pares is None:
        salvar_debug(alvo, f"notas_{nome}")
        if alvo is not page:
            alvo.close()
        raise RuntimeError("tabela de notas não encontrada")
    if alvo is not page:
        alvo.close()

    notas = {}
    for col, val in pares:
        partes = {p.strip().lower() for p in col.split("/")}
        if not col or re.search(r"matr|nome", col, re.I) or partes & IGNORAR or val in VAZIOS:
            continue
        notas[col] = val
    return notas


def coletar() -> tuple[str, dict[str, dict[str, str]], list[str]]:
    """Devolve (período, {disciplina: {coluna: valor}}, [disciplinas que falharam])."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS)
        page = browser.new_page(locale="pt-BR")
        page.set_default_timeout(30_000)
        try:
            login(page)
            periodo, nomes = listar_turmas(page)
            print(f"[info] período {periodo}: {len(nomes)} turmas")

            resultado, falhas = {}, []
            for nome in nomes:
                try:
                    resultado[nome] = notas_da_turma(page, nome)
                    print(f"  ✓ {nome}: {len(resultado[nome])} nota(s)")
                except Exception as e:  # noqa: BLE001
                    falhas.append(nome)
                    print(f"  ✗ {nome}: {e}")
                    salvar_debug(page, f"falha_{nome}")

            if not resultado:
                raise RuntimeError("Nenhuma turma pôde ser lida.")
            return periodo, resultado, falhas

        except PWTimeout:
            salvar_debug(page, "timeout")
            raise RuntimeError("Timeout: SIGAA lento/fora do ar ou elemento não encontrado.")
        finally:
            try:
                page.goto(f"{BASE}/logar.do?dispatch=logOff", timeout=10_000)
            except Exception:  # noqa: BLE001
                pass
            browser.close()


# --------------------------------------------------------------------------- #
def main() -> int:
    if not USER or not PASS:
        print("Defina SIGAA_USER e SIGAA_PASS.")
        return 2

    estado = carregar_estado()
    agora = datetime.now(timezone.utc).isoformat(timespec="minutes")

    try:
        periodo, por_disc, falhas = coletar()
    except Exception as e:  # noqa: BLE001
        estado["falhas_seguidas"] = estado.get("falhas_seguidas", 0) + 1
        salvar_estado(estado)
        print(f"[erro] {e} (falhas seguidas: {estado['falhas_seguidas']})")
        if estado["falhas_seguidas"] == AVISAR_APOS_FALHAS:
            notificar(f"⚠️ Monitor do SIGAA falhou {AVISAR_APOS_FALHAS}x seguidas: {e}\n"
                      "Veja o artifact 'debug' no GitHub Actions.")
        return 1

    base_nova = estado.get("versao") != VERSAO_ESTADO or estado.get("periodo") != periodo
    antigos = {} if base_nova else estado.get("disciplinas", {})

    disciplinas, mudancas = {}, []
    for disc, notas in por_disc.items():
        hs = {h(f"{periodo}|{disc}|{col}={val}"): f"{disc}: {col} = {val}" for col, val in notas.items()}
        disciplinas[disc] = sorted(hs)
        velhos = set(antigos.get(disc, []))
        mudancas += [txt for k, txt in hs.items() if k not in velhos]
    for disc in falhas:                      # turma que falhou agora: mantém o que já sabíamos
        if disc in antigos:
            disciplinas[disc] = antigos[disc]

    total = sum(len(n) for n in por_disc.values())
    print(f"[ok] período {periodo}: {total} notas em {len(por_disc)} turmas, "
          f"{0 if base_nova else len(mudancas)} novas/alteradas"
          + (f", {len(falhas)} turma(s) com erro" if falhas else ""))

    if base_nova:
        if estado.get("periodo") and estado.get("periodo") != periodo:
            notificar(f"📚 Novo período no SIGAA: {periodo}. Monitorando {len(por_disc)} turmas "
                      f"({total} notas já lançadas).")
        else:
            notificar(f"✅ Monitor do SIGAA ativo — {periodo}, {len(por_disc)} turmas "
                      f"({total} notas já lançadas).")
    elif mudancas:
        corpo = "\n".join(f"• {m}" for m in sorted(mudancas)[:15])
        extra = f"\n(+{len(mudancas) - 15} outras)" if len(mudancas) > 15 else ""
        notificar(f"📢 Nota nova no SIGAA ({periodo}):\n{corpo}{extra}")
    else:
        hora = datetime.now(timezone(timedelta(hours=-3))).strftime("%d/%m %H:%M")
        notificar(f"🔎 Verifiquei o SIGAA às {hora}: nenhuma nota nova ou alterada"
                  + (f" ({len(falhas)} turma(s) não puderam ser lidas)." if falhas else "."))

    salvar_estado({
        "versao": VERSAO_ESTADO,
        "periodo": periodo,
        "disciplinas": disciplinas,
        "falhas_seguidas": 0,
        "ultima_ok": agora,
    })
    return 0


if __name__ == "__main__":
    sys.exit(main())