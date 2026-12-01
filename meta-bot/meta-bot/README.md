# Meta Runs bot – Docker

## Asennus (kerran)

1. Asenna Docker: `curl -fsSL https://get.docker.com | sudo sh` ja `sudo usermod -aG docker $USER`, kirjaudu ulos ja takaisin.
2. Hae koodi: `git clone https://github.com/LP7257/Meta_Manager.git ~/meta-bot && cd ~/meta-bot`
3. Luo data-kansio: `mkdir -p data && sudo chown -R 1000:1000 data`
4. Kopioi Windowsilta `.env` kansioon `~/meta-bot/` ja `meta.db` kansioon `~/meta-bot/data/`,
   sitten `sed -i '1s/^\xEF\xBB\xBF//; s/\r$//' .env` ja `sudo chown 1000:1000 data/meta.db`.
5. Sammuta botti Windowsilta.
6. Käynnistä: `docker compose up -d --build`

## Käyttö

| Mitä | Komento |
|---|---|
| Loki | `docker compose logs -f` |
| Päivitys GitHubista | `git pull && docker compose up -d --build` |
| Uudelleenkäynnistys (`.env` muuttui) | `docker compose up -d` |
| Pysäytys | `docker compose down` |
| Tila | `docker compose ps` |

## Hyvä tietää

- `data/meta.db` on botin muisti. Varmuuskopioi se ja `.env`. Ne eivät kuulu GitHubiin (`.gitignore`).
- `data/tmp/` on videoiden työkansio levyllä.
- `install.sh` + `meta-bot.service` ovat vaihtoehto ilman Dockeria. Älä käytä molempia yhtä aikaa.
