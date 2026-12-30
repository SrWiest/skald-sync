<p align="center"><img src="docs/banner.png" alt="skald-sync" width="100%"></p>

<p align="center">

![Python](https://img.shields.io/badge/Python-0f8a6a?style=flat-square) ![stdlib](https://img.shields.io/badge/stdlib-0f8a6a?style=flat-square) ![licença MIT](https://img.shields.io/badge/licença_MIT-f2bd45?style=flat-square)

</p>

## Descrição
Servidor local de sincronização do Skald entre aparelhos (celular e PC). Escuta em `127.0.0.1:8098` e é destinado a ficar atrás do nginx sob o prefixo `/sync/*`. Não exige conta nem e-mail: um aparelho cria um grupo e recebe um código de pareamento de 8 caracteres válido por 10 minutos; o outro aparelho informa o código para compartilhar os mesmos dados. Cada grupo armazena um único documento JSON (playlists, favoritos, histórico e tocando agora) com controle de versão. O PUT só grava quando `versao_base` é igual à versão atual; caso contrário, retorna 409 com os dados atuais para o cliente mesclar e reenviar.

## Recursos
- Pareamento por código temporário (8 caracteres, alfabeto sem caracteres ambíguos, expiração de 600 segundos).
- Autenticação via cabeçalhos `X-Sync-Id` e `X-Sync-Segredo`; o segredo é armazenado apenas como hash SHA-256.
- API REST sob `/sync/*`:
  - `POST /sync/registrar` → `{id, segredo, codigo, expira}`
  - `POST /sync/parear` → aceita `{codigo}` e retorna `{id, segredo}`
  - `POST /sync/codigo` → gera um novo código de pareamento (autenticado)
  - `GET /sync/dados` → `{versao, dados, atualizado}` (autenticado)
  - `PUT /sync/dados` → gravação condicional por versão; `{versao}` ou `409` (autenticado)
  - `DELETE /sync/dados` → remove o grupo (autenticado)
- Limite de 120 requisições por IP por hora.
- Persistência em arquivos JSON individuais em `~/skald-sync` com gravação atômica.
- Servidor multithread (`ThreadingHTTPServer`).

## Requisitos
- Python 3 (somente biblioteca padrão; sem dependências externas).

## Instalação e uso
Execute `python3 skald-sync.py`. O servidor inicia em `127.0.0.1:8098` e cria o diretório `~/skald-sync` com permissões `0o700`. A API fica disponível sob `/sync/*`.

## Testes
```sh
python3 -m unittest test_skald_sync.py
```

## Licença
MIT
