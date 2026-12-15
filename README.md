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
- Botti ei koskaan ota haltuun muiden bottien viestejä (esim. Theory Librarianin sisällysluettelo ja `[↑ Contents]`-linkki).
- Discordissa käsin poistettu run/note/viesti putoaa listalta itsestään; sen kopio jää arkistokanavaan, kunnes se tyhjennetään **Clear all** -napilla. Poistot kirjataan tauluun `removed_runs`.
- Käynnistyessään botti tarkistaa kaikki ketjut (poistetut pois, offline-aikana tulleet viestit sisään), joten Sync- ja Republish-nappeja ei enää ole.

## Season folders

Paneelin **Season folders** -nappi (salasana `SEASON_PASSWORD`, oletus `admin1`) lukee seuraavan kauden kokoonpanon pelin omasta konfiguraatiosta ja näyttää esikatselun; kansiot tehdään vasta **Create folders** -napista. Aja kauden viimeisinä päivinä, kun nykyisen kauden kansiot ovat vielä auki (niistä botti päättelee, mikä kausi on menossa).

- `.env`: `TACTICUS_USER_ID` (minkä tahansa tilin user id) ja `TACTICUS_INSTALL_ID` (mikä tahansa UUID, esim. `python3 -c "import uuid; print(uuid.uuid4())"`). Client secretiä ei tarvita.
- Jos esikatselu valittaa tuntemattomasta bossista tai foorumista, lisää `data/season_names.json`:
  ```json
  {"units": {"GuildBoss2Boss1TyranTervigon": "Tervigon"},
   "forums": {"Tervigon": 123456789012345678},
   "skip": ["L4 Thad"]}
  ```
  `skip` = kansiot, joita ei koskaan tehdä (tier + nimi). Muutos tulee voimaan heti, ei uudelleenkäynnistystä.
- Pelin konfiguraatio tallennetaan `data/cache/`-kansioon (vain uusin versio).
- Kansiot tehdään L4:stä ylöspäin (`SEASON_FIRST_TIER=L4` .env:ssä; L1 ottaa mukaan kaikki). Tagit: bossin tai sivubossin tagi (jos sivubossilla ei ole omaa, pääbossin) + Mythic M-kansioille / Legendary L-kansioille.
- Vanhan kauden kansioiden sulkeminen ja Epic-postit tehdään vielä käsin.

