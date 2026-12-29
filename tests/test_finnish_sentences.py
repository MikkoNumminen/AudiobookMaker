"""How ordinary Finnish sentences with numbers and signs are read aloud.

Each pair is a written sentence and what the listener should hear. A wrong
form here still sounds fluent, so no check on the audio can find it.
"""

from __future__ import annotations

import time

import pytest

from src.tts_normalizer import normalize_text

TEXT_THAT_WAS_LOST = [
    ("Olympialaiset (Helsingissä kesällä 1952) olivat menestys.",
     "Olympialaiset (Helsingissä kesällä tuhat yhdeksänsataa viisikymmentä"
     " kaksi) olivat menestys."),
    ("Laki (Suomessa vuodesta 1906) antoi naisille äänioikeuden.",
     "Laki (Suomessa vuodesta tuhat yhdeksänsataa kuusi) antoi naisille "
     "äänioikeuden."),
    ("Taide (kaikissa muodoissaan) on tärkeää.",
     "Taide (kaikissa muodoissaan) on tärkeää."),
    ("Rakennus (rakennettu 1950) myytiin.",
     "Rakennus (rakennettu tuhat yhdeksänsataa viisikymmentä) myytiin."),
    ("Hanke maksoi 5 miljoonaa €.",
     "Hanke maksoi viisi miljoonaa euroa."),
    ("Virhe on < 5 %.",
     "Virhe on alle viisi prosenttia."),
    ("CO₂-päästöt kasvoivat.",
     "see oo kaksi-päästöt kasvoivat."),
    ("Lämpötila oli –15 °C.",
     "Lämpötila oli miinus viisitoista celsiusastetta."),
    ("Lain 5 a §:n mukaan",
     "Lain pykälä viisi aa mukaan"),
    ("Lain 5–7 § kumotaan.",
     "Lain pykälät viisi seitsemän kumotaan."),
    ("Tutkimus & kehitys",
     "Tutkimus ja kehitys"),
]

CITATIONS_ARE_SKIPPED = [
    ("Väite (Virtanen & Korhonen 2005, 12–14; Mäki 1999) on tosi.",
     "Väite on tosi."),
    ("Kirja (Oxford: Oxford University Press, 1996) ilmestyi.",
     "Kirja ilmestyi."),
    ("Johdanto ........ 5",
     "Johdanto"),
]

TIMES_AND_DATES = [
    ("Juna lähtee klo 14.30 ja saapuu klo 16.05.",
     "Juna lähtee kello neljätoista kolmekymmentä ja saapuu kello "
     "kuusitoista nolla viisi."),
    ("Hän heräsi kello 6.30.",
     "Hän heräsi kello kuusi kolmekymmentä."),
    ("Avoinna klo 9.00–17.30.",
     "Avoinna kello yhdeksän seitsemäntoista kolmekymmentä."),
    ("Avoinna klo 9–17.",
     "Avoinna kello yhdeksän seitsemäntoista."),
    ("Hän saapui 5. joulukuuta 1939.",
     "Hän saapui viides joulukuuta tuhat yhdeksänsataa kolmekymmentä yhdeksän."),
    ("Kokous on 23. joulukuuta.",
     "Kokous on kahdeskymmenes kolmas joulukuuta."),
    ("Kokous pidetään 5.12. kello 18.",
     "Kokous pidetään viides joulukuuta kello kahdeksantoista."),
    ("Ottelu pelattiin 1.5. Olympiastadionilla.",
     "Ottelu pelattiin ensimmäinen toukokuuta Olympiastadionilla."),
    ("Tule 5.12. Hän odottaa.",
     "Tule viides joulukuuta. Hän odottaa."),
    ("Avoinna 1.6.–31.8.2024.",
     "Avoinna ensimmäisestä kesäkuuta kolmanteenkymmenenteen ensimmäiseen "
     "elokuuta kaksituhatta kaksikymmentä neljä."),
    ("Loma on 5.–7.3.2024.",
     "Loma on viidennestä seitsemänteen maaliskuuta kaksituhatta "
     "kaksikymmentä neljä."),
    ("Hän juoksi maratonin ajassa 2:05:30.",
     "Hän juoksi maratonin ajassa kaksi nolla viisi kolmekymmentä."),
    ("Joh. 3:16 on tunnettu jae.",
     "Joh. kolme, kuusitoista on tunnettu jae."),
]

ORDINALS = [
    ("Asun 5. kerroksessa.",
     "Asun viidennessä kerroksessa."),
    ("Kirjan 2. painos ilmestyi 18. vuosisadalla.",
     "Kirjan toinen painos ilmestyi kahdeksannellatoista vuosisadalla."),
    ("1. ja 2. luokka",
     "ensimmäinen ja toinen luokka"),
    ("1.-6. luokat opiskelevat täällä.",
     "ensimmäisestä kuudenteen luokat opiskelevat täällä."),
    ("Se rakennettiin 16.-17. vuosisadalla.",
     "Se rakennettiin kuudennellatoista ja seitsemännellätoista vuosisadalla."),
    ("Se on maan 2. suurin kaupunki.",
     "Se on maan toiseksi suurin kaupunki."),
    ("Luku 5. alkaa tästä.",
     "Luku viisi. alkaa tästä."),
    ("3.-luokkalainen lähti.",
     "kolmasluokkalainen lähti."),
    ("Hän oli 3:s.",
     "Hän oli kolmas."),
    ("Hän sijoittui 5:nneksi.",
     "Hän sijoittui viidenneksi."),
]

ROMAN_NUMERALS = [
    ("Hän voitti MM-kisat.",
     "Hän voitti äm äm-kisat."),
    ("CD:llä on kuvia.",
     "see deellä on kuvia."),
    ("DI Matti Virtanen puhui.",
     "dee ii Matti Virtanen puhui."),
    ("Paidan koko on XL.",
     "Paidan koko on äks äl."),
    ("OSA II",
     "OSA kaksi"),
    ("Kustaa III:n aikana",
     "Kustaa kolmannen aikana"),
    ("II maailmansota alkoi.",
     "toinen maailmansota alkoi."),
    ("XIX vuosisadan alussa",
     "yhdeksännentoista vuosisadan alussa"),
    ("Aleksanteri I antoi käskyn.",
     "Aleksanteri ensimmäinen antoi käskyn."),
    ("Maria V. Korhonen puhui.",
     "Maria V. Korhonen puhui."),
]

WORDS_IN_CAPITALS = [
    ("LUKU 1",
     "LUKU yksi"),
    ("Hän on NIIN ihana. APUA!",
     "Hän on NIIN ihana. APUA!"),
    ("HUS:ssa hoidettiin potilaita. HUS:iin otettiin potilaita.",
     "Husissa hoidettiin potilaita. Husiin otettiin potilaita."),
    ("EU-maat päättivät asiasta.",
     "ee uu-maat päättivät asiasta."),
]

AGREEMENT = [
    ("Luvussa kuvataan 20 tapausta.",
     "Luvussa kuvataan kaksikymmentä tapausta."),
    ("Sivulla 5 on 12 kuvaa.",
     "Sivulla viidellä on kaksitoista kuvaa."),
    ("Vuosina 1914–1918 kuoli 40 miljoonaa ihmistä.",
     "Vuosina tuhat yhdeksänsataa neljätoista tuhat yhdeksänsataa "
     "kahdeksantoista kuoli neljäkymmentä miljoonaa ihmistä."),
    ("Asennus on kuvattu kohdassa 3.1.2.",
     "Asennus on kuvattu kohdassa kolme piste yksi piste kaksi."),
    ("Hän palasi 5 minuutin kuluttua.",
     "Hän palasi viiden minuutin kuluttua."),
    ("Yhtiö toimii 12 maassa.",
     "Yhtiö toimii kahdessatoista maassa."),
    ("3 lapsen äiti",
     "kolmen lapsen äiti"),
    ("Sivuilla 3, 5 ja 7 on kuva.",
     "Sivuilla kolmella, viidellä ja seitsemällä on kuva."),
]

ABBREVIATIONS = [
    ("V. Mäkinen johti kokousta.",
     "V. Mäkinen johti kokousta."),
    ("N. Korhonen kirjoitti kirjeen.",
     "N. Korhonen kirjoitti kirjeen."),
    ("Matka kesti n. tunnin.",
     "Matka kesti noin tunnin."),
    ("Virtanen v. Suomi",
     "Virtanen vastaan Suomi"),
    ("Hän ei jaa. Hän pitää kaiken itse.",
     "Hän ei jaa. Hän pitää kaiken itse."),
    ("Se oli 753 eaa. Sitten se kasvoi.",
     "Se oli seitsemänsataa viisikymmentä kolme ennen ajanlaskun alkua. "
     "Sitten se kasvoi."),
    ("Hän osti omenoita jne. Sitten hän lähti.",
     "Hän osti omenoita ja niin edelleen. Sitten hän lähti."),
    ("Vastuu on EU:n. Se on selvä.",
     "Vastuu on ee uun. Se on selvä."),
    ("Matti Virtanen (s. 1950, k. 2010) oli kirjailija.",
     "Matti Virtanen (syntynyt tuhat yhdeksänsataa viisikymmentä, kuollut "
     "kaksituhatta kymmenen) oli kirjailija."),
    ("Ks. Mäkinen 1999 s. 45.",
     "katso Mäkinen tuhat yhdeksänsataa yhdeksänkymmentä yhdeksän sivu "
     "neljäkymmentä viisi."),
    ("Ks. N:o 5.",
     "katso numero viisi."),
]

UNITS = [
    ("Levyn paksuus on 5 mm. Se riittää.",
     "Levyn paksuus on viisi millimetriä. Se riittää."),
    ("Poika 12 v. karkasi kotoa.",
     "Poika kaksitoista vuotta karkasi kotoa."),
    ("Lainan 5 %:n korko on korkea.",
     "Lainan viiden prosentin korko on korkea."),
    ("Lainan 2,5 %:n korko on matala.",
     "Lainan kaksi pilkku viiden prosentin korko on matala."),
    ("20 %:lla on auto.",
     "kahdellakymmenellä prosentilla on auto."),
    ("Uuni on 200 °C:ssa.",
     "Uuni on kahdessasadassa celsiusasteessa."),
    ("Kannatus nousi 5 %-yksikköä.",
     "Kannatus nousi viisi prosenttiyksikköä."),
    ("Asunto on 75 m2 ja piha 50 m².",
     "Asunto on seitsemänkymmentä viisi neliömetriä ja piha viisikymmentä "
     "neliömetriä."),
    ("Nopeus oli 80 km/h.",
     "Nopeus oli kahdeksankymmentä kilometriä tunnissa."),
    ("Se kesti 2 t 15 min.",
     "Se kesti kaksi tuntia viisitoista minuuttia."),
    ("Lisää 1 dl sokeria.",
     "Lisää yksi desilitra sokeria."),
    ("Lisää 1/2 dl vettä ja 1½ dl maitoa.",
     "Lisää puoli desilitraa vettä ja yksi ja puoli desilitraa maitoa."),
    ("Noin 3/4 vastaajista jäi.",
     "Noin kolme neljäsosaa vastaajista jäi."),
    ("Asunto on 3h+k.",
     "Asunto on kolme huonetta ja keittiö."),
    ("Hinta on $1.5M.",
     "Hinta on yksi pilkku viisi miljoonaa dollaria."),
]

NUMBERS = [
    ("Hinta oli 10.000 markkaa.",
     "Hinta oli kymmenentuhatta markkaa."),
    ("Kuva 3.10 esittää tilannetta.",
     "Kuva kolme piste kymmenen esittää tilannetta."),
    ("Python 3.10 julkaistiin.",
     "Python kolme piste kymmenen julkaistiin."),
    ("Soita numeroon 040 123 4567.",
     "Soita numeroon nolla neljä nolla, yksi kaksi kolme, neljä viisi "
     "kuusi seitsemän."),
    ("Postinumero on 00100 Helsinki.",
     "Postinumero on nolla nolla yksi nolla nolla Helsinki."),
    ("Kuva on kooltaan 10x15 cm.",
     "Kuva on kooltaan kymmenen kertaa viisitoista senttimetriä."),
    ("3a-luokka lähti retkelle.",
     "kolme aa-luokka lähti retkelle."),
    ("10⁶ solua",
     "kymmenen potenssiin kuusi solua"),
]

NOTE_MARKS = [
    ("Yläviite² kertoo lisää.",
     "Yläviite kertoo lisää."),
    ("Talous kasvoi.³ Sen jälkeen se supistui.",
     "Talous kasvoi. Sen jälkeen se supistui."),
]


@pytest.mark.parametrize("written,spoken", [
    *TEXT_THAT_WAS_LOST, *CITATIONS_ARE_SKIPPED, *TIMES_AND_DATES, *ORDINALS,
    *ROMAN_NUMERALS, *WORDS_IN_CAPITALS, *AGREEMENT, *ABBREVIATIONS, *UNITS,
    *NUMBERS, *NOTE_MARKS,
])
def test_sentence(written, spoken):
    assert normalize_text(written, "fi").strip() == spoken


def test_an_unclosed_parenthesis_loses_nothing():
    text = "Hän tuli (Matti vuonna 1950 kotiin.\n\na) työ ja b) koulu"
    spoken = normalize_text(text, "fi")
    for word in ("Matti", "kotiin", "työ", "koulu"):
        assert word in spoken


def test_an_unclosed_parenthesis_is_not_slow():
    """It took minutes, and froze the window meanwhile."""
    text = "(Aa " + "Bb osti 5 leipää vuonna 1999 ja lähti. " * 1000
    start = time.perf_counter()
    normalize_text(text, "fi")
    assert time.perf_counter() - start < 20


@pytest.mark.parametrize("rule", ["=====", "+++++", "- - - -", "*****"])
@pytest.mark.parametrize("lang", ["fi", "en"])
def test_a_drawn_line_is_not_read(rule, lang):
    spoken = normalize_text(f"Alku\n{rule}\nLoppu tuli.", lang)
    assert spoken.split() == ["Alku.", "Loppu", "tuli."]
