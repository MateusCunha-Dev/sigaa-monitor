# Monitor de notas do SIGAA (CEFET-MG)

Verifica "Ensino > Consultar Minhas Notas" a cada 6 h e avisa no Telegram / e-mail / WhatsApp quando aparece algo novo.
Roda de graça no GitHub Actions. Uso pessoal, com a sua própria conta.

## 1. Testar no seu PC primeiro

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium

export SIGAA_USER="seu_login" SIGAA_PASS="sua_senha"     # Windows (PowerShell): $env:SIGAA_USER="..."
export TELEGRAM_TOKEN="..." TELEGRAM_CHAT_ID="..."
HEADLESS=0 python sigaa_monitor.py                       # abre o navegador para você ver
```

Se travar no menu, abra `debug/*.png` e `debug/*.html` e ajuste os seletores
(ou as variáveis `MENU_ENSINO` / `MENU_NOTAS`).

Para simular "nota nova": apague uma linha de `estado/notas.json` e rode de novo.

## 2. Bot do Telegram (2 min)

1. No Telegram, fale com **@BotFather** → `/newbot` → copie o token.
2. Mande qualquer mensagem para o seu bot.
3. Abra `https://api.telegram.org/bot<TOKEN>/getUpdates` → copie `chat.id`.

## 3. Subir no GitHub

1. Crie um repositório **privado** e envie estes arquivos.
2. Settings → Secrets and variables → Actions → *New repository secret*:
   `SIGAA_USER`, `SIGAA_PASS`, `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID`
   (opcionais: `SMTP_USER`, `SMTP_PASS`, `EMAIL_TO`, `CALLMEBOT_PHONE`, `CALLMEBOT_APIKEY`).
3. Aba Actions → *monitor-sigaa* → **Run workflow** para testar.

## 4. Férias

Aba Actions → *monitor-sigaa* → `...` → **Disable workflow**. Para voltar, **Enable workflow**.

## Custo estimado

Cada execução leva ~1–2 min (instalar Chromium é a parte lenta).
4 execuções/dia × 30 dias × 2 min ≈ 240 min/mês, bem abaixo da cota gratuita de repositório privado.
