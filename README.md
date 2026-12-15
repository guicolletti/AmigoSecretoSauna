# 🎁 Amigo Secreto (login com Discord)

- Login pelo Discord; o nome vem preenchido (dá para mudar).
- Cada um escreve o que quer ganhar e envia até 8 imagens de referência.
- Só a própria pessoa, quem a tirou no sorteio e o admin veem as imagens.
- Admin: define o prazo de inscrição, inclui/remove pessoas, sorteia quando quiser e pode desfazer o sorteio.
- O sorteio forma uma roda única: ninguém tira a si mesmo e não sai A↔B. Nem o admin vê os pares.

## 1. Criar o app no Discord

1. Abra https://discord.com/developers/applications → **New Application**.
2. Em **OAuth2**, copie o **Client ID** e o **Client Secret**.
3. Em **OAuth2 → Redirects**, adicione `http://localhost:5000/callback`
   (quando o site estiver online, adicione também `https://SEU-DOMINIO/callback`).

## 2. Configurar

Copie o `.env.example` para `.env`:

```powershell
Copy-Item .env.example .env
```

Preencha no `.env`:

- `DISCORD_CLIENT_ID` e `DISCORD_CLIENT_SECRET`
- `ADMIN_DISCORD_IDS`: o seu ID do Discord (ative **Configurações → Avançado → Modo desenvolvedor**,
  clique com o botão direito no seu nome → **Copiar ID do usuário**). Vários admins: separe por vírgula.
- `SECRET_KEY`: gere uma com o comando abaixo.

```powershell
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))"
```

## 3. Rodar

Na primeira vez, crie o ambiente e instale as dependências:

```powershell
py -m venv .venv
```

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Depois, para iniciar:

```powershell
.\.venv\Scripts\python.exe app.py
```

Abra http://localhost:5000.

## Testar sem Discord

Coloque `DEV_LOGIN=1` no `.env`: aparece um link “Login de teste” na página inicial,
que cria usuários falsos (use o ID do admin para entrar como admin). **Volte para `0` antes de colocar online.**

## Colocar online (Render + Supabase)

No plano grátis do Render os arquivos do servidor somem a cada reinício, então em produção
o banco fica no Postgres do Supabase e as imagens no Supabase Storage.

### A. Supabase

1. Crie um projeto em https://supabase.com (guarde a senha do banco).
2. **Banco:** clique em **Connect** (no topo do projeto) → aba de connection string →
   escolha **Session pooler** (o Render não conecta pelo "Direct connection", que é só IPv6).
   Copie a URL e troque `[YOUR-PASSWORD]` pela senha do banco. Esse é o `DATABASE_URL`.
   As tabelas são criadas sozinhas quando o site inicia.
3. **Imagens:** **Storage → New bucket**, nome `referencias`, deixe **Public bucket desligado**.
4. **Chaves:** **Project Settings → API Keys**: copie a **Secret key** (ou a `service_role` em "Legacy")
   → `SUPABASE_SECRET_KEY`. A **Project URL** (`https://xxxx.supabase.co`) → `SUPABASE_URL`.
   A secret key dá acesso total ao projeto: só coloque no Render/.env, nunca no código.

### B. GitHub

O Render publica a partir de um repositório no GitHub (pode ser privado).
Envie todos os arquivos **menos** `.env`, `.venv/` e `data/` (o `.gitignore` já ignora esses).
Coloque seus GIFs em `static/gifs/` antes de enviar.

### C. Render

1. https://dashboard.render.com → **New → Blueprint** → escolha o repositório.
   Ele lê o `render.yaml` e cria o serviço (plano grátis).
2. Preencha as variáveis que ele pedir: `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`,
   `ADMIN_DISCORD_IDS`, `DATABASE_URL`, `SUPABASE_URL`, `SUPABASE_SECRET_KEY`.
   Em `DISCORD_REDIRECT_URI` coloque `https://NOME-DO-SERVICO.onrender.com/callback`
   (o endereço aparece no topo do serviço; se ainda não souber, coloque depois e salve de novo).
3. No **Discord Developer Portal → OAuth2 → Redirects**, adicione esse mesmo endereço `…/callback`.
4. Abra o site e entre com o Discord.

No plano grátis o site "dorme" depois de ~15 min parado e o primeiro acesso demora cerca de 1 minuto.
Os dados ficam no Supabase, então nada se perde.
