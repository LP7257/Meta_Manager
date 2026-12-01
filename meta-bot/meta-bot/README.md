# Meta Runs bot – Linux-palvelin

## Siirto Windowsilta

1. Kopioi tämä kansio palvelimelle, esim. `/srv/meta-bot`.
2. Kopioi Windows-koneelta samaan kansioon:
   - `.env` (tokenit ja kanava-ID:t)
   - `meta.db` (botin muisti: kansiot, järjestys, viestien ID:t). Ilman tätä botti aloittaa tyhjästä.
3. Sammuta botti Windowsilta. Kaksi samaa bottia yhtä aikaa käsittelee jokaisen viestin kahdesti.
4. Palvelimella:
   ```
   cd /srv/meta-bot
   bash install.sh
   ```
   Skripti asentaa Pythonin, ffmpegin ja riippuvuudet, korjaa Windowsin rivinvaihdot `.env`:stä
   ja käynnistää botin systemd-palveluna, joka käynnistyy myös palvelimen uudelleenkäynnistyksen jälkeen.

## Käyttö

| Mitä | Komento |
|---|---|
| Loki livenä | `journalctl -u meta-bot -f` |
| Uudelleenkäynnistys (esim. `.env`-muutoksen tai päivityksen jälkeen) | `sudo systemctl restart meta-bot` |
| Pysäytys | `sudo systemctl stop meta-bot` |
| Tila | `systemctl status meta-bot` |

Päivitys: korvaa `bot.py` / `db.py` / `media.py` ja aja `sudo systemctl restart meta-bot`.

## Hyvä tietää

- Väliaikaiset videotiedostot menevät kansioon `tmp/` botin viereen (levylle, ei RAM-muistiin).
  Varaa levytilaa vähintään 2–3× suurimman ladattavan videon verran.
- Varmuuskopioi `meta.db` ja `.env`. Muu sisältö on Discordissa (arkistokanava).
