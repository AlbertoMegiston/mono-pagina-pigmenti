#!/usr/bin/env python3
"""
Test del backend: schema e migrazione, lettura dell'Excel del brand, regola
di verifica con scan, importazione da clgadmin e dal pannello, codice di
verifica via email (con un Mailgun finto locale).

    cd backend/vps && python3 -m unittest -v test_clg

Nessun servizio in ascolto e' richiesto: il database e' temporaneo (CLG_DB e
CLG_SALT_FILE vengono impostate prima di importare i moduli, che le leggono
all'import) e il server di verifica viene avviato su una porta libera solo
per i test HTTP. Nessuna email parte davvero: MAILGUN_API_BASE punta a un
http.server locale che registra le richieste. I test sull'Excel reale
saltano se il file non c'e' o se Pillow/zxing-cpp non sono installati; il
confronto con la regola JavaScript della pagina salta senza node.
"""

import base64
import contextlib
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
import zipfile
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

QUI = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="clg-test-")
DB = os.path.join(TMP, "clg.db")
os.environ["CLG_DB"] = DB
os.environ["CLG_SALT_FILE"] = os.path.join(TMP, "ip-salt")
# La modalita' di sviluppo cambierebbe tutti gli esiti: la suite parte sempre
# con il mock spento e lo accende solo dove serve (TestMockValidation).
os.environ.pop("CLG_MOCK_VALIDATION", None)
sys.path.insert(0, QUI)

import admin_server  # noqa: E402
import clg_datamatrix  # noqa: E402
import clg_excel  # noqa: E402
import clg_import  # noqa: E402
import clg_mail  # noqa: E402
import verify_server  # noqa: E402

EXCEL = os.path.normpath(os.path.join(QUI, "..", "..", "riferimenti",
                                      "Barcode_DataMatrix_Office2019.xlsm"))
# Mappa (foglio, riga, testo decodificato) estratta a parte: se indicata,
# controlliamo che i payload letti da noi la contengano.
RIFERIMENTO = os.environ.get("CLG_TEST_RIFERIMENTO", "")
HA_EXCEL = os.path.exists(EXCEL)
DECODIFICA = clg_excel.DECODIFICA_DISPONIBILE
# La terza copia della regola di estrazione e' in JavaScript, nella pagina:
# con node a disposizione la eseguiamo sugli stessi casi.
PAGINA = os.path.normpath(os.path.join(QUI, "..", "..", "code", "index.html"))
NODE = shutil.which("node")

# Schema della prima versione, senza le colonne del DataMatrix.
SCHEMA_VECCHIO = """
CREATE TABLE codes (
  code TEXT PRIMARY KEY,
  status TEXT NOT NULL DEFAULT 'valid' CHECK (status IN ('valid', 'suspicious', 'revoked')),
  batch TEXT, note TEXT, created_at INTEGER NOT NULL);
CREATE TABLE checks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL, outcome TEXT NOT NULL,
  ts INTEGER NOT NULL, ip_hash TEXT, ctx TEXT);
CREATE INDEX checks_code_ts ON checks (code, ts);
"""

PAYLOAD_ESEMPIO = "L1S156100062S0051-V0024-M-99PROI20250017229-739 184 173 203"
PNG_BIANCO = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAQAAAAECAIAAAAmkwkpAAAAFElEQVR4nGP8//8/AwwwMSAB3BwAlm4DBfIlvvkAAAAASUVORK5CYII=")


def db_nuovo():
    for suffisso in ("", "-wal", "-shm"):
        try:
            os.remove(DB + suffisso)
        except FileNotFoundError:
            pass
    verify_server.init_db()


def db_vecchio():
    for suffisso in ("", "-wal", "-shm"):
        try:
            os.remove(DB + suffisso)
        except FileNotFoundError:
            pass
    with sqlite3.connect(DB) as cx:
        cx.executescript(SCHEMA_VECCHIO)


def colonne(tabella):
    with sqlite3.connect(DB) as cx:
        return [r[1] for r in cx.execute("PRAGMA table_info(%s)" % tabella)]


def query(sql, par=()):
    with sqlite3.connect(DB) as cx:
        return cx.execute(sql, par).fetchall()


def zip_di(voci, compressione=zipfile.ZIP_DEFLATED):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compressione) as z:
        for nome, dati in voci.items():
            z.writestr(nome, dati)
    return buf.getvalue()


def con_voce(dati_zip, nome, nuovo):
    """Lo stesso zip con una voce sostituita (o aggiunta)."""
    voci = {}
    with zipfile.ZipFile(io.BytesIO(dati_zip)) as z:
        for n in z.namelist():
            voci[n] = z.read(n)
    voci[nome] = nuovo
    return zip_di(voci)


def importa_cli(file, **kw):
    args = Namespace(db=DB, file=file, lotto=kw.get("lotto", "test"),
                     stato=kw.get("stato"), codice_da=kw.get("codice_da", "colonna"))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        clg_import.cmd_importa(args)
    return out.getvalue()


def xlsx_sintetico(celle, ancore, altezze=None):
    """Un .xlsx minimo: un foglio, celle inline ({"E1": "..."}), immagini
    ancorate come [(col0, riga0, off0, riga1, off1, png)] e un pulsante
    (xdr:sp) in H1 come nel file del brand, che va ignorato."""
    NS_M = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    NS_P = "http://schemas.openxmlformats.org/package/2006/relationships"
    NS_X = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
    NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
    altezze = altezze or {}
    per_riga = {}
    for rif, val in celle.items():
        n = int("".join(ch for ch in rif if ch.isdigit()))
        per_riga.setdefault(n, []).append((rif, val))
    righe_xml = ""
    for n in sorted(set(per_riga) | set(altezze)):
        ht = ' ht="%s" customHeight="1"' % altezze[n] if n in altezze else ""
        cs = "".join('<c r="%s" t="inlineStr"><is><t>%s</t></is></c>' % (rif, val)
                     for rif, val in per_riga.get(n, []))
        righe_xml += '<row r="%d"%s>%s</row>' % (n, ht, cs)
    sheet = ('<worksheet xmlns="%s" xmlns:r="%s"><sheetFormatPr defaultRowHeight="14.4"/>'
             '<sheetData>%s</sheetData><drawing r:id="rId1"/></worksheet>'
             % (NS_M, NS_R, righe_xml))

    def anc(col, r0, off0, r1, off1, corpo):
        return ('<xdr:twoCellAnchor><xdr:from><xdr:col>%d</xdr:col><xdr:colOff>0</xdr:colOff>'
                '<xdr:row>%d</xdr:row><xdr:rowOff>%d</xdr:rowOff></xdr:from>'
                '<xdr:to><xdr:col>%d</xdr:col><xdr:colOff>0</xdr:colOff>'
                '<xdr:row>%d</xdr:row><xdr:rowOff>%d</xdr:rowOff></xdr:to>%s'
                '<xdr:clientData/></xdr:twoCellAnchor>' % (col, r0, off0, col, r1, off1, corpo))

    pulsante = anc(7, 0, 0, 0, 381000,
                   '<xdr:sp><xdr:nvSpPr><xdr:cNvPr id="2" name="btn"/><xdr:cNvSpPr/></xdr:nvSpPr>'
                   '<xdr:spPr/></xdr:sp>')
    pics, rels, media = "", "", {}
    for i, (col, r0, off0, r1, off1, png) in enumerate(ancore, start=1):
        pics += anc(col, r0, off0, r1, off1,
                    '<xdr:pic><xdr:nvPicPr><xdr:cNvPr id="%d" name="DM_%d"/><xdr:cNvPicPr/>'
                    '</xdr:nvPicPr><xdr:blipFill><a:blip r:embed="rId%d"/></xdr:blipFill>'
                    '<xdr:spPr/></xdr:pic>' % (10 + i, i, i))
        rels += ('<Relationship Id="rId%d" Type="%s/image" Target="../media/image%d.png"/>'
                 % (i, NS_R, i))
        media["xl/media/image%d.png" % i] = png
    drawing = '<xdr:wsDr xmlns:xdr="%s" xmlns:a="%s" xmlns:r="%s">%s%s</xdr:wsDr>' % (
        NS_X, NS_A, NS_R, pulsante, pics)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/'
                   'package/2006/content-types"><Default Extension="png" ContentType="image/png"/>'
                   '<Default Extension="xml" ContentType="application/xml"/></Types>')
        z.writestr("xl/workbook.xml", '<workbook xmlns="%s" xmlns:r="%s"><sheets>'
                   '<sheet name="prova" sheetId="1" r:id="rId1"/></sheets></workbook>' % (NS_M, NS_R))
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="%s"><Relationship Id="rId1" '
                   'Type="%s/worksheet" Target="worksheets/sheet1.xml"/></Relationships>' % (NS_P, NS_R))
        z.writestr("xl/worksheets/sheet1.xml", sheet)
        z.writestr("xl/worksheets/_rels/sheet1.xml.rels", '<Relationships xmlns="%s"><Relationship '
                   'Id="rId1" Type="%s/drawing" Target="../drawings/drawing1.xml"/></Relationships>'
                   % (NS_P, NS_R))
        z.writestr("xl/drawings/drawing1.xml", drawing)
        z.writestr("xl/drawings/_rels/drawing1.xml.rels",
                   '<Relationships xmlns="%s">%s</Relationships>' % (NS_P, rels))
        for nome, png in media.items():
            z.writestr(nome, png)
    return buf.getvalue()


class TestEstrazioneCodice(unittest.TestCase):
    CASI = [
        (PAYLOAD_ESEMPIO, "739184173203"),
        ("99PROI20250017229", ""),
        ("https://certllogo.com/?clg=123456789012", "123456789012"),
        ("1234567890123", ""),
        ("123.456.789.012", "123456789012"),
        ("123456789012", "123456789012"),
        ("a 111 222 333 444 b 555 666 777 888", "555666777888"),
        ("x1234 567 890 123", ""),
        # Il doppio spazio spezza il secondo gruppo: vale il primo.
        ("739 184 173 203 x 555  666 777 888", "739184173203"),
        # Cifre non ASCII (arabe, a larghezza piena): per JavaScript non sono
        # cifre, quindi nemmeno per noi (re.ASCII).
        ("clg=\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669\u0660\u0661\u0662", ""),
        ("x\u0661\u0662\u0663 \u0664\u0665\u0666 \u0667\u0668\u0669 \u0660\u0661\u0662", ""),
        ("\uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18\uff19\uff10\uff11\uff12", ""),
        ("\u0663123456789012", "123456789012"),
        ("clg=\u0663123456789012", "123456789012"),
        ("", ""),
        (None, ""),
    ]

    def test_esempi_della_specifica(self):
        for testo, atteso in self.CASI:
            with self.subTest(testo=testo):
                self.assertEqual(verify_server.extract_code(testo), atteso)

    def test_le_due_implementazioni_coincidono(self):
        # verify_server resta un file autonomo, quindi la regola e' scritta
        # due volte: qui ci accertiamo che non divergano.
        for testo, _ in self.CASI:
            with self.subTest(testo=testo):
                self.assertEqual(clg_excel.estrai_codice(testo), verify_server.extract_code(testo))

    @unittest.skipUnless(NODE and os.path.exists(PAGINA), "servono node e code/index.html")
    def test_coincide_con_la_pagina(self):
        with open(PAGINA, encoding="utf-8") as f:
            m = re.search(r"function extractCode\(text\) \{.*?\n  \}\n", f.read(), re.S)
        self.assertIsNotNone(m, "extractCode non trovata nella pagina")
        casi = [t for t, _ in self.CASI]
        script = (m.group(0) +
                  "console.log(JSON.stringify(JSON.parse(process.argv[1]).map(extractCode)));")
        out = subprocess.run([NODE, "-e", script, json.dumps(casi)],
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), [verify_server.extract_code(t) for t in casi])

    def test_normalizzazione(self):
        self.assertEqual(verify_server.normalize_payload("  a \n b\t\tc "), "a b c")
        self.assertEqual(clg_excel.normalizza_payload("a  b"), verify_server.normalize_payload("a  b"))


class TestMigrazione(unittest.TestCase):
    def test_schema_vecchio_viene_migrato(self):
        db_vecchio()
        with sqlite3.connect(DB) as cx:
            cx.execute("INSERT INTO codes (code, status, batch, created_at) VALUES ('123456789012','revoked','v1',1)")
            cx.execute("INSERT INTO checks (code, outcome, ts) VALUES ('123456789012','fake',1)")
        self.assertNotIn("payload_norm", colonne("codes"))
        verify_server.init_db()
        for c in ("payload", "payload_norm", "article", "variant", "size", "internal_id", "sheet"):
            self.assertIn(c, colonne("codes"))
        self.assertIn("scanned", colonne("checks"))
        self.assertIn("payload_ok", colonne("checks"))
        self.assertTrue(query("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_codes_payload'"))
        # La tabella dei codici via email nasce con la stessa migrazione.
        self.assertTrue(query("SELECT 1 FROM sqlite_master WHERE type='table' AND name='otp'"))
        self.assertEqual(colonne("otp"), ["email_hash", "code_hash", "created_at", "expires_at",
                                          "attempts", "sends", "first_send_at", "ip_hash"])
        # I dati esistenti restano, con i default per le colonne nuove.
        self.assertEqual(query("SELECT status, batch, payload FROM codes"), [("revoked", "v1", None)])
        self.assertEqual(query("SELECT scanned, payload_ok FROM checks"), [(0, None)])
        # Rilanciare la migrazione non fa danni.
        verify_server.init_db()
        self.assertEqual(colonne("codes").count("payload"), 1)

    def test_schema_nuovo_e_identico_a_quello_migrato(self):
        db_vecchio()
        verify_server.init_db()
        migrato = (set(colonne("codes")), set(colonne("checks")))
        db_nuovo()
        self.assertEqual((set(colonne("codes")), set(colonne("checks"))), migrato)

    def test_clgadmin_e_pannello_assicurano_le_colonne(self):
        db_vecchio()
        cx = sqlite3.connect(DB)
        clg_import.assicura_colonne(cx)
        cx.close()
        self.assertIn("payload_norm", colonne("codes"))


class TestExcelSintetico(unittest.TestCase):
    """Casi che non dipendono dal file del brand."""

    def _png_datamatrix(self):
        if not (HA_EXCEL and DECODIFICA):
            return PNG_BIANCO, None
        riga = next(r for r in clg_excel.leggi_excel(EXCEL, decodifica=False)
                    if r["foglio"] == "6100062" and r["riga"] == 2)
        return riga["immagine"], clg_excel.decodifica_immagine(riga["immagine"])[0]

    def test_immagine_in_colonna_diversa_e_pulsante_ignorato(self):
        png, atteso = self._png_datamatrix()
        dati = xlsx_sintetico({"A1": "ART-", "B1": "V1-", "C1": "S-", "D1": "ID1-", "E1": "000 000 000 001"},
                              [(7, 0, 0, 0, 781050, png)], {1: 64.5})
        righe = clg_excel.leggi_excel(dati)
        self.assertEqual(len(righe), 1)
        r = righe[0]
        self.assertEqual((r["foglio"], r["riga"], r["colonna_immagine"]), ("prova", 1, "H"))
        self.assertEqual(r["immagine"], png)
        if atteso:
            self.assertEqual(r["payload"], atteso)
        an = clg_excel.analizza(righe)[0]  # origine predefinita: colonna E
        self.assertEqual((an["article"], an["variant"], an["size"], an["internal_id"]),
                         ("ART", "V1", "S", "ID1"))
        self.assertEqual((an["codice_colonna"], an["code"]), ("000000000001", "000000000001"))
        if atteso:
            self.assertEqual(an["payload"], atteso)
            self.assertTrue(an["discordante"])
            self.assertEqual(clg_excel.analizza(righe, "barcode")[0]["code"],
                             clg_excel.estrai_codice(atteso))

    def test_colonna_e_non_valida_con_datamatrix_letto(self):
        # Origine predefinita: senza un codice valido in E la riga si scarta
        # anche se il DataMatrix si legge, e il motivo lo dice.
        png, atteso = self._png_datamatrix()
        if not atteso:
            self.skipTest("servono l'Excel del brand e Pillow/zxing-cpp")
        dati = xlsx_sintetico({"E1": "abc"}, [(5, 0, 0, 0, 781050, png)])
        an = clg_excel.analizza(clg_excel.leggi_excel(dati))
        self.assertEqual((an[0]["valido"], an[0]["code"], an[0]["codice_barcode"], an[0]["motivo"]),
                         (False, "", "739184173203", "colonna E vuota o non valida"))
        self.assertEqual(clg_excel.analizza(clg_excel.leggi_excel(dati), "barcode")[0]["code"],
                         "739184173203")

    def test_due_immagini_vince_la_colonna_del_barcode(self):
        dati = xlsx_sintetico({"E1": "000 000 000 001"},
                              [(7, 0, 0, 0, 781050, PNG_BIANCO), (5, 0, 0, 0, 781050, PNG_BIANCO + b"x")])
        r = clg_excel.leggi_excel(dati, decodifica=False)[0]
        self.assertEqual(r["colonna_immagine"], "F")
        self.assertEqual(r["immagine"], PNG_BIANCO + b"x")

    def test_immagine_a_cavallo_va_nella_riga_dove_sta_per_la_parte_maggiore(self):
        # Come nel file del brand: ancorata alla riga 1 con uno scostamento
        # quasi pari all'altezza (64.5 pt = 819150 EMU), finisce nella riga 2.
        dati = xlsx_sintetico({"E1": "000 000 000 001", "E2": "000 000 000 002"},
                              [(5, 0, 0, 0, 781050, PNG_BIANCO),
                               (5, 0, 815339, 1, 781049, PNG_BIANCO + b"2")],
                              {1: 64.5, 2: 64.5})
        righe = clg_excel.leggi_excel(dati, decodifica=False)
        self.assertEqual([(r["riga"], r["immagine"]) for r in righe],
                         [(1, PNG_BIANCO), (2, PNG_BIANCO + b"2")])

    def test_riga_senza_immagine_e_senza_codice_viene_saltata(self):
        dati = xlsx_sintetico({"A1": "x", "E2": "000 000 000 002"}, [])
        righe = clg_excel.leggi_excel(dati, decodifica=False)
        self.assertEqual([r["riga"] for r in righe], [2])
        self.assertEqual(righe[0]["motivo"], "nessuna immagine")

    def test_origine_colonna_e_ripiego(self):
        dati = xlsx_sintetico({"E1": "111 222 333 444", "E2": "abc"}, [(5, 1, 0, 1, 781050, PNG_BIANCO)])
        righe = clg_excel.leggi_excel(dati, decodifica=False)
        an = clg_excel.analizza(righe, "barcode")
        self.assertEqual([r["code"] for r in an], ["111222333444", ""])
        self.assertEqual([r["valido"] for r in an], [True, False])
        rp = clg_excel.riepilogo(an)
        self.assertEqual((rp["totale"], rp["validi"], rp["scartati"], rp["senza_immagine"]), (2, 1, 1, 1))
        col = clg_excel.analizza(righe, "colonna")
        self.assertEqual([r["code"] for r in col], ["111222333444", ""])
        self.assertEqual([r["code"] for r in clg_excel.analizza(righe)], ["111222333444", ""])  # predefinita
        with self.assertRaises(ValueError):
            clg_excel.analizza(righe, "altro")

    def test_protezioni(self):
        with self.assertRaises(clg_excel.ExcelNonValido):
            clg_excel.leggi_excel(b"non sono uno zip")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("a.txt", "x")
        with self.assertRaises(clg_excel.ExcelNonValido):  # manca xl/workbook.xml
            clg_excel.leggi_excel(buf.getvalue())
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for i in range(2001):
                z.writestr("xl/v%d" % i, "")
        with self.assertRaisesRegex(clg_excel.ExcelNonValido, "troppe voci"):
            clg_excel.leggi_excel(buf.getvalue())
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("xl/workbook.xml", "<x/>")
            z.writestr("xl/grande", b"\0" * (51 * 1024 * 1024))
        with self.assertRaisesRegex(clg_excel.ExcelNonValido, "troppo grande"):
            clg_excel.leggi_excel(buf.getvalue())

    def test_xml_malformato_o_voce_corrotta(self):
        # Zip valido ma con una parte rovinata (upload interrotto, file
        # danneggiato): errore pulito, non un ParseError/BadZipFile che
        # risale fino al pannello o a clgadmin.
        buono = xlsx_sintetico({"E1": "111 222 333 444"}, [])
        rotti = {
            "workbook troncato": zip_di({"xl/workbook.xml": "<workbook><sheets><sheet"}),
            "foglio troncato": con_voce(buono, "xl/worksheets/sheet1.xml", "<worksheet><sheetData><row"),
            "sharedStrings troncato": con_voce(buono, "xl/sharedStrings.xml", "<sst><si><t>oops"),
            "rels rotto": con_voce(buono, "xl/_rels/workbook.xml.rels", "<Relationships"),
            # CRC errato: zip non compresso con un byte cambiato nel contenuto.
            "CRC errato": zip_di({"xl/workbook.xml": "<workbook/>"}, zipfile.ZIP_STORED)
                          .replace(b"<workbook/>", b"<workbooX/>"),
        }
        for nome, dati in rotti.items():
            with self.subTest(nome):
                with self.assertRaisesRegex(clg_excel.ExcelNonValido, "non leggibile"):
                    clg_excel.leggi_excel(dati)
                risp = admin_server.importa_file("lista.xlsx", dati, "barcode", "valid", False, "", True)
                self.assertIn("File non leggibile", risp.get("errore", ""))
        percorso = os.path.join(TMP, "rotto.xlsx")
        with open(percorso, "wb") as f:
            f.write(rotti["workbook troncato"])
        db_nuovo()
        with self.assertRaises(SystemExit) as cm:
            importa_cli(percorso)
        self.assertIn("file non leggibile", str(cm.exception))
        # Controllo: lo stesso zip integro si legge.
        self.assertEqual(len(clg_excel.leggi_excel(buono, decodifica=False)), 1)

    def test_cifre_non_ascii_non_sono_un_codice(self):
        # La pagina tiene solo 0-9: un codice con cifre a larghezza piena non
        # potrebbe mai essere verificato, quindi non entra in lista (ne'
        # dall'Excel ne' dal testo).
        dati = xlsx_sintetico({"E1": "\uff11\uff12\uff13 \uff14\uff15\uff16 \uff17\uff18\uff19 \uff10\uff11\uff12",
                               "E2": "123 456 789 012"}, [])
        an = clg_excel.analizza(clg_excel.leggi_excel(dati, decodifica=False))
        self.assertEqual([(r["code"], r["valido"]) for r in an], [("", False), ("123456789012", True)])
        db_nuovo()
        self.assertEqual(admin_server.importa("\uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18\uff19\uff10\uff11\uff12\n",
                                              "valid", False)["saltati"], 1)
        self.assertEqual(query("SELECT COUNT(*) FROM codes"), [(0,)])

    def test_e_excel(self):
        self.assertTrue(clg_excel.e_excel("lista.XLSM"))
        self.assertTrue(clg_excel.e_excel("lista.bin", b"PK\x03\x04..."))
        self.assertFalse(clg_excel.e_excel("lista.csv", b"code\n1234"))


@unittest.skipUnless(HA_EXCEL, "Excel del brand non presente in riferimenti/")
class TestExcelReale(unittest.TestCase):
    def test_lettura_senza_decodifica(self):
        righe = clg_excel.leggi_excel(EXCEL, decodifica=False)
        self.assertEqual(len(righe), 95)
        self.assertEqual(sorted({r["foglio"] for r in righe}), ["2100027", "6100001", "6100060", "6100062"])
        # Ogni riga ha la sua immagine: le "senza immagine" della prima
        # estrazione erano un artefatto degli anchor a cavallo di due righe.
        self.assertEqual(sum(1 for r in righe if r["immagine"]), 95)
        self.assertEqual({r["colonna_immagine"] for r in righe}, {"F"})
        self.assertEqual({r["riga"] for r in righe if r["riga"] == 1}, {1})
        self.assertEqual(len({r["immagine"] for r in righe}), 95)  # nessun doppione
        self.assertTrue(all(r["payload"] is None for r in righe))

    @unittest.skipUnless(DECODIFICA, "Pillow/zxing-cpp non installati")
    def test_decodifica_e_analisi(self):
        # Con origine "barcode" il codice e' il numero dentro al DataMatrix.
        righe, rp = clg_excel.analizza_file(EXCEL, origine_codice="barcode")
        self.assertEqual(rp["totale"], 95)
        self.assertEqual(rp["validi"], 95)
        self.assertEqual(rp["con_payload"], 95)
        self.assertEqual(rp["senza_immagine"], 0)
        self.assertEqual(rp["non_decodificabili"], 0)
        self.assertEqual(rp["discordanti"], 90)
        self.assertEqual(rp["fogli"], ["6100062", "6100001", "6100060", "2100027"])
        self.assertEqual(len({r["code"] for r in righe}), 95)
        for r in righe:
            with self.subTest(foglio=r["foglio"], riga=r["riga"]):
                # Il DataMatrix e' A+B+C+D+codice: taglia e identificativo
                # dentro al payload devono essere quelli della riga (e' la
                # prova che l'immagine e' stata attribuita alla riga giusta).
                self.assertIn("-%s-%s-" % (r["size"], r["internal_id"]), r["payload"])
                self.assertEqual(r["code"], r["codice_barcode"])
                self.assertEqual(r["formato"], "data_matrix")
                self.assertFalse(r["article"].endswith("-"))
        r2 = next(r for r in righe if r["foglio"] == "6100062" and r["riga"] == 2)
        self.assertEqual(r2["payload"], PAYLOAD_ESEMPIO)
        self.assertEqual((r2["code"], r2["codice_colonna"], r2["discordante"]),
                         ("739184173203", "678104772975", True))
        self.assertEqual((r2["article"], r2["variant"], r2["size"], r2["internal_id"]),
                         ("L1S156100062S0051", "V0024", "M", "99PROI20250017229"))
        # La prima riga di ogni foglio ha E costante (non formula): concorda.
        for r in righe:
            if r["riga"] == 1:
                self.assertFalse(r["discordante"])

    @unittest.skipUnless(DECODIFICA and RIFERIMENTO and os.path.exists(RIFERIMENTO),
                         "mappa di riferimento non indicata (CLG_TEST_RIFERIMENTO)")
    def test_contro_la_mappa_di_riferimento(self):
        righe, _ = clg_excel.analizza_file(EXCEL)
        with open(RIFERIMENTO, encoding="utf-8") as f:
            rif = json.load(f)
        attesi = {v for r in rif for v in (r.get("barcodes") or {}).values() if v}
        self.assertGreaterEqual(len(attesi), 91)
        self.assertTrue(attesi <= {r["payload"] for r in righe})

    @unittest.skipUnless(DECODIFICA, "Pillow/zxing-cpp non installati")
    def test_origine_colonna(self):
        righe, rp = clg_excel.analizza_file(EXCEL, origine_codice="colonna")
        self.assertEqual(rp["validi"], 95)
        self.assertTrue(all(r["code"] == r["codice_colonna"] for r in righe))
        self.assertEqual(rp["con_payload"], 95)  # il barcode si salva comunque

    @unittest.skipUnless(DECODIFICA, "Pillow/zxing-cpp non installati")
    def test_predefinita_e_la_colonna_e(self):
        # Senza indicare l'origine il codice e' quello della colonna E e il
        # DataMatrix della riga resta come suo barcode: e' il caso del brand.
        righe, rp = clg_excel.analizza_file(EXCEL)
        self.assertEqual((rp["validi"], rp["con_payload"], rp["discordanti"]), (95, 95, 90))
        self.assertTrue(all(r["code"] == r["codice_colonna"] for r in righe))
        r2 = next(r for r in righe if r["foglio"] == "6100062" and r["riga"] == 2)
        self.assertEqual((r2["code"], r2["codice_barcode"], r2["discordante"], r2["payload"]),
                         ("678104772975", "739184173203", True, PAYLOAD_ESEMPIO))


@unittest.skipUnless(HA_EXCEL and DECODIFICA, "servono l'Excel del brand e Pillow/zxing-cpp")
class TestImportazione(unittest.TestCase):
    def setUp(self):
        db_nuovo()

    def test_clgadmin_importa_excel(self):
        # Origine predefinita: il codice e' quello della colonna E e il
        # DataMatrix della riga e' registrato come suo barcode.
        out = importa_cli(EXCEL, lotto="lotto-A")
        self.assertIn("importati: 95   aggiornati: 0   scartati: 0", out)
        self.assertIn("discordanti (numero nel DataMatrix diverso dalla colonna E): 90", out)
        self.assertIn("senza immagine: 0", out)
        self.assertEqual(query("SELECT COUNT(*), COUNT(payload_norm) FROM codes"), [(95, 95)])
        riga = query("SELECT status, batch, payload, payload_norm, article, variant, size, "
                     "internal_id, sheet FROM codes WHERE code = '678104772975'")[0]
        self.assertEqual(riga, ("valid", "lotto-A", PAYLOAD_ESEMPIO, PAYLOAD_ESEMPIO,
                                "L1S156100062S0051", "V0024", "M", "99PROI20250017229", "6100062"))
        # Il numero dentro al DataMatrix non e' un codice della lista.
        self.assertEqual(query("SELECT COUNT(*) FROM codes WHERE code = '739184173203'"), [(0,)])
        # Secondo passaggio: tutto aggiornato, niente doppioni.
        out = importa_cli(EXCEL, lotto="lotto-B")
        self.assertIn("importati: 0   aggiornati: 95", out)
        self.assertEqual(query("SELECT COUNT(*) FROM codes"), [(95,)])
        self.assertEqual(query("SELECT batch FROM codes WHERE code = '678104772975'"), [("lotto-B",)])

    def test_clgadmin_importa_excel_codice_dal_barcode(self):
        out = importa_cli(EXCEL, lotto="lotto-A", codice_da="barcode")
        self.assertIn("importati: 95   aggiornati: 0   scartati: 0", out)
        self.assertEqual(query("SELECT COUNT(*), COUNT(payload_norm) FROM codes"), [(95, 95)])
        self.assertEqual(query("SELECT payload FROM codes WHERE code = '739184173203'"), [(PAYLOAD_ESEMPIO,)])
        self.assertEqual(query("SELECT COUNT(*) FROM codes WHERE code = '678104772975'"), [(0,)])

    def test_scan_e_codice_digitato_danno_lo_stesso_esito(self):
        # Il caso del brand: il cliente scansiona il DataMatrix del cartellino
        # oppure digita il codice della colonna E, e in entrambi i casi
        # l'esito e' "autentico". La pagina, allo scan, manda il payload e il
        # numero che ne ha estratto (quello dentro al DataMatrix): decide la
        # riga del payload, non quel numero.
        importa_cli(EXCEL)
        self.assertEqual(verify_server.verdict("739184173203", "h1", PAYLOAD_ESEMPIO),
                         ("genuine", "scan", "678104772975", 1))
        self.assertEqual(verify_server.verdict("678104772975", "h2"),
                         ("genuine", "code", "678104772975", None))
        # Il numero dentro al DataMatrix, digitato da solo, non e' in lista.
        self.assertEqual(verify_server.verdict("739184173203", "h3")[0], "not_found")
        # Un altro DataMatrix con dentro il codice di una riga registrata: falso.
        self.assertEqual(verify_server.verdict("678104772975", "h4", "ALTRO-678 104 772 975"),
                         ("fake", "scan", "678104772975", 0))

    def test_reimportare_non_cambia_lo_stato_se_non_indicato(self):
        importa_cli(EXCEL)
        with sqlite3.connect(DB) as cx:
            cx.execute("UPDATE codes SET status = 'revoked' WHERE code = '678104772975'")
        importa_cli(EXCEL)
        self.assertEqual(query("SELECT status FROM codes WHERE code = '678104772975'"), [("revoked",)])
        importa_cli(EXCEL, stato="valid")
        self.assertEqual(query("SELECT status FROM codes WHERE code = '678104772975'"), [("valid",)])

    def test_importare_da_testo_non_cancella_il_barcode(self):
        importa_cli(EXCEL)
        txt = os.path.join(TMP, "lista.txt")
        with open(txt, "w") as f:
            f.write("678104772975\n000000000009\nabc\n")
        out = importa_cli(txt)
        self.assertIn("inseriti: 1   aggiornati: 1   saltati: 1", out)
        self.assertEqual(query("SELECT payload FROM codes WHERE code = '678104772975'"), [(PAYLOAD_ESEMPIO,)])
        self.assertEqual(query("SELECT status, payload FROM codes WHERE code = '000000000009'"),
                         [("valid", None)])

    def test_cli_predefinita_dalla_colonna_e(self):
        # Il default vero di argparse (clgadmin senza --codice-da), non quello
        # del Namespace usato dagli altri test.
        r = subprocess.run([sys.executable, os.path.join(QUI, "clg_import.py"), "--db", DB,
                            "importa", EXCEL, "--lotto", "cli"],
                           capture_output=True, text=True,
                           env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("importati: 95", r.stdout)
        self.assertEqual(query("SELECT payload, batch FROM codes WHERE code = '678104772975'"),
                         [(PAYLOAD_ESEMPIO, "cli")])
        self.assertEqual(query("SELECT COUNT(*) FROM codes WHERE code = '739184173203'"), [(0,)])

    def test_pannello_anteprima_poi_importa(self):
        with open(EXCEL, "rb") as f:
            dati = f.read()
        # Origine non indicata (o sconosciuta): vale la colonna E.
        ant = admin_server.importa_file("Barcode.xlsm", dati, "", "valid", False, "lotto-P", True)
        self.assertTrue(ant.get("ok"), ant)
        self.assertTrue(ant["anteprima"])
        self.assertEqual(ant["origine"], "colonna")
        self.assertEqual((ant["totale"], ant["validi"], ant["discordanti"], ant["senza_immagine"],
                          ant["non_decodificabili"]), (95, 95, 90, 0, 0))
        self.assertEqual(len(ant["righe"]), 10)
        self.assertEqual(ant["righe"][1]["codice_barcode"], "739184173203")
        self.assertEqual(ant["righe"][1]["codice_colonna"], "678104772975")
        self.assertEqual(ant["righe"][1]["taglia"], "M")
        self.assertEqual(ant["righe"][1]["articolo"], "L1S156100062S0051")
        self.assertEqual(query("SELECT COUNT(*) FROM codes"), [(0,)])  # niente scritto
        imp = admin_server.importa_file("Barcode.xlsm", dati, "colonna", "valid", False, "lotto-P", False)
        self.assertEqual((imp["nuovi"], imp["aggiornati"]), (95, 0))
        self.assertEqual(query("SELECT COUNT(*), COUNT(payload_norm) FROM codes WHERE batch = 'lotto-P'"),
                         [(95, 95)])
        self.assertEqual(query("SELECT payload FROM codes WHERE code = '678104772975'"), [(PAYLOAD_ESEMPIO,)])
        # Elenco e statistiche mostrano i campi nuovi.
        el = admin_server.elenco_codici("99PROI20250017229")
        self.assertEqual(el["totale"], 1)
        self.assertEqual(el["righe"][0]["taglia"], "M")
        self.assertTrue(el["righe"][0]["barcode"])
        self.assertEqual(admin_server.elenco_codici("", 90)["righe"].__len__(), 5)
        self.assertEqual(admin_server.stato_lista()["con_barcode"], 95)
        # Sostituisci: svuota e ricarica (qui con il numero nel DataMatrix come codice).
        imp = admin_server.importa_file("b.xlsm", dati, "barcode", "suspicious", True, "", False)
        self.assertEqual(query("SELECT COUNT(*) FROM codes WHERE status = 'suspicious' AND batch = 'pannello'"),
                         [(95,)])
        self.assertEqual(query("SELECT COUNT(*) FROM codes WHERE code = '739184173203'"), [(1,)])
        self.assertEqual(query("SELECT COUNT(*) FROM codes WHERE code = '678104772975'"), [(0,)])

    def test_reimportare_dopo_aver_installato_la_decodifica(self):
        # Origine "barcode". Prima importazione senza Pillow/zxing-cpp: i
        # codici vengono dalla colonna E come ripiego. Reimportando con la
        # decodifica attiva i codici dei barcode sono altri: l'upsert non
        # tocca i vecchi, che resterebbero in lista come validi.
        # L'importazione deve dirlo, e "Sostituisci" li toglie.
        vecchio = clg_excel.DECODIFICA_DISPONIBILE
        clg_excel.DECODIFICA_DISPONIBILE = False
        try:
            out = importa_cli(EXCEL, codice_da="barcode")
        finally:
            clg_excel.DECODIFICA_DISPONIBILE = vecchio
        self.assertIn("non decodificabili: 95", out)
        self.assertIn("svuota la lista (clgadmin svuota --conferma) prima di reimportare", out)
        self.assertEqual(query("SELECT COUNT(*), COUNT(payload_norm) FROM codes"), [(95, 0)])
        out = importa_cli(EXCEL, codice_da="barcode")
        self.assertIn("importati: 90   aggiornati: 5", out)
        self.assertEqual(query("SELECT COUNT(*) FROM codes WHERE payload_norm IS NULL"), [(90,)])
        self.assertIn("ATTENZIONE: 90 codici degli stessi fogli restano in lista senza barcode", out)
        with open(EXCEL, "rb") as f:
            dati = f.read()
        ant = admin_server.importa_file("b.xlsm", dati, "barcode", "valid", False, "", True)
        self.assertEqual(ant["residui_senza_barcode"], 90)
        self.assertEqual(query("SELECT COUNT(*) FROM codes"), [(185,)])  # anteprima: niente scritto
        imp = admin_server.importa_file("b.xlsm", dati, "barcode", "valid", True, "", False)
        self.assertEqual(imp["residui_senza_barcode"], 0)
        self.assertEqual(query("SELECT COUNT(*), COUNT(payload_norm) FROM codes"), [(95, 95)])
        # Reimportare una lista pulita non segnala nulla.
        self.assertNotIn("ATTENZIONE", importa_cli(EXCEL, codice_da="barcode"))

    def test_reimportare_dopo_aver_installato_la_decodifica_colonna(self):
        # Origine predefinita: i codici (colonna E) sono gli stessi con o
        # senza lettura dei DataMatrix, quindi reimportando lo stesso file i
        # barcode si aggiungono alle righe esistenti, senza svuotare nulla.
        vecchio = clg_excel.DECODIFICA_DISPONIBILE
        clg_excel.DECODIFICA_DISPONIBILE = False
        try:
            out = importa_cli(EXCEL)
        finally:
            clg_excel.DECODIFICA_DISPONIBILE = vecchio
        self.assertIn("non decodificabili: 95", out)
        self.assertIn("reimporta lo stesso file", out)
        self.assertNotIn("svuota la lista", out)
        self.assertEqual(query("SELECT COUNT(*), COUNT(payload_norm) FROM codes"), [(95, 0)])
        out = importa_cli(EXCEL)
        self.assertIn("importati: 0   aggiornati: 95", out)
        self.assertNotIn("ATTENZIONE", out)
        self.assertEqual(query("SELECT COUNT(*), COUNT(payload_norm) FROM codes"), [(95, 95)])
        self.assertEqual(query("SELECT payload FROM codes WHERE code = '678104772975'"), [(PAYLOAD_ESEMPIO,)])

    def test_pannello_non_importa_senza_conferma_se_i_datamatrix_non_si_leggono(self):
        # Immagini non lette: il pannello si ferma e chiede conferma, con
        # qualunque origine del codice; con forza importa, senza barcode.
        with open(EXCEL, "rb") as f:
            dati = f.read()
        vecchio = clg_excel.DECODIFICA_DISPONIBILE
        clg_excel.DECODIFICA_DISPONIBILE = False
        try:
            for origine in ("colonna", "barcode"):
                with self.subTest(origine=origine):
                    prima = query("SELECT COUNT(*) FROM codes")
                    imp = admin_server.importa_file("b.xlsm", dati, origine, "valid", True, "", False)
                    self.assertTrue(imp.get("serve_conferma"))
                    self.assertIn("95 immagini", imp["errore"])
                    self.assertIn("senza il loro barcode", imp["errore"])
                    self.assertEqual(query("SELECT COUNT(*) FROM codes"), prima)  # niente scritto
            imp = admin_server.importa_file("b.xlsm", dati, "colonna", "valid", True, "", False,
                                            forza=True)
            self.assertNotIn("errore", imp)
            self.assertEqual(query("SELECT COUNT(*), COUNT(payload_norm) FROM codes"), [(95, 0)])
            self.assertEqual(query("SELECT COUNT(*) FROM codes WHERE code = '678104772975'"), [(1,)])
        finally:
            clg_excel.DECODIFICA_DISPONIBILE = vecchio

    def test_pannello_rifiuta_file_non_excel(self):
        self.assertIn("errore", admin_server.importa_file("lista.txt", b"123456789012\n", "barcode",
                                                          "valid", False, "", True))
        self.assertIn("errore", admin_server.importa_file("x.xlsx", b"PK\x03\x04rotto", "barcode",
                                                          "valid", False, "", True))


class TestDataMatrix(unittest.TestCase):
    """DataMatrix per i codici a mano: stessa forma dei cartellini del brand,
    registrati come barcode emesso, letti dalla stessa regola."""
    C = "555666777888"

    def setUp(self):
        db_nuovo()
        with sqlite3.connect(DB) as cx:
            cx.execute("INSERT INTO codes (code, status, created_at, article, size) "
                       "VALUES (?, 'valid', 1, 'ART01', 'M')", (self.C,))
            cx.execute("INSERT INTO codes (code, status, created_at, payload, payload_norm) "
                       "VALUES ('739184173203', 'valid', 1, ?, ?)", (PAYLOAD_ESEMPIO, PAYLOAD_ESEMPIO))

    def test_payload_nella_forma_del_brand(self):
        self.assertEqual(clg_datamatrix.componi_payload(self.C), "555 666 777 888")
        self.assertEqual(clg_datamatrix.componi_payload(self.C, "L1S156100062S0051-", "V0024", "M", "99PROI20250017229"),
                         "L1S156100062S0051-V0024-M-99PROI20250017229-555 666 777 888")
        self.assertEqual(clg_datamatrix.componi_payload(self.C, article="", size="XL"), "XL-555 666 777 888")
        for p in (clg_datamatrix.componi_payload(self.C), clg_datamatrix.componi_payload(self.C, "A", "B", "C", "D")):
            self.assertEqual(verify_server.extract_code(p), self.C)
        with self.assertRaises(ValueError):
            clg_datamatrix.componi_payload(self.C, article="con spazio")
        with self.assertRaises(ValueError):
            clg_datamatrix.componi_payload(self.C, size="M-L")
        with self.assertRaises(ValueError):
            clg_datamatrix.componi_payload("12345")

    @unittest.skipUnless(clg_datamatrix.GENERAZIONE_DISPONIBILE, "servono Pillow e zxing-cpp")
    def test_immagine_quadrata_e_rileggibile(self):
        p = clg_datamatrix.componi_payload(self.C, "L1S156100062S0051", "V0024", "M", "99PROI20250017229")
        img = clg_datamatrix.genera(p)
        self.assertTrue(img["png"].startswith(b"\x89PNG"))
        self.assertIn("<svg", img["svg"])
        from PIL import Image
        im = Image.open(io.BytesIO(img["png"]))
        self.assertEqual(im.width, im.height)
        self.assertTrue(clg_datamatrix.rilegge(img["png"], p))
        # e la lettura generica dell'importazione (formato incluso) lo capisce
        payload, formato, motivo = clg_excel.decodifica_immagine(img["png"])
        self.assertEqual((payload, formato, motivo), (p, "data_matrix", None))

    def test_registrazione_e_regola_di_verifica(self):
        cx = sqlite3.connect(DB)
        p = clg_datamatrix.componi_payload(self.C, "ART01", size="M")
        self.assertEqual(clg_import.registra_barcode(cx, "000000000000", p), "assente")
        self.assertEqual(clg_import.registra_barcode(cx, self.C, p, {"article": "ART01", "size": "M"}), "ok")
        self.assertEqual(clg_import.registra_barcode(cx, self.C, "altro"), "gia_registrato")
        self.assertEqual(query("SELECT payload, payload_norm FROM codes WHERE code = ?", (self.C,)), [(p, p)])
        # Allo scan vale solo quel barcode: giusto -> genuine via scan;
        # un altro DataMatrix con dentro lo stesso codice -> fake.
        self.assertEqual(verify_server.verdict(self.C, "h1", p)[:2], ("genuine", "scan"))
        self.assertEqual(verify_server.verdict(self.C, "h1", "X-" + p)[:2], ("fake", "scan"))
        self.assertEqual(clg_import.registra_barcode(cx, self.C, "X-" + p, sostituisci=True), "ok")
        self.assertEqual(verify_server.verdict(self.C, "h1", "X-" + p)[:2], ("genuine", "scan"))
        cx.close()

    @unittest.skipUnless(clg_datamatrix.GENERAZIONE_DISPONIBILE, "servono Pillow e zxing-cpp")
    def test_pannello_genera_registra_e_ristampa(self):
        r = admin_server.genera_datamatrix(self.C, {"article": "ART01", "size": "M"})
        self.assertEqual((r.get("ok"), r["registrato"], r["payload"]), (True, "nuovo", "ART01-M-555 666 777 888"))
        self.assertTrue(base64.b64decode(r["png_b64"]).startswith(b"\x89PNG"))
        # seconda volta senza sostituisci: ristampa, campi ignorati, niente cambia
        r2 = admin_server.genera_datamatrix(self.C, {"article": "ALTRO"})
        self.assertEqual((r2["registrato"], r2["payload"]), ("esistente", "ART01-M-555 666 777 888"))
        # con sostituisci: nuovo contenuto
        r3 = admin_server.genera_datamatrix(self.C, {"article": "ALTRO"}, sostituisci=True)
        self.assertEqual((r3["registrato"], r3["payload"]), ("sostituito", "ALTRO-555 666 777 888"))
        self.assertEqual(query("SELECT payload FROM codes WHERE code = ?", (self.C,)), [("ALTRO-555 666 777 888",)])
        # un codice del brand: si ristampa il suo
        rb = admin_server.genera_datamatrix("739184173203", {})
        self.assertEqual((rb["registrato"], rb["payload"]), ("esistente", PAYLOAD_ESEMPIO))
        self.assertIn("errore", admin_server.genera_datamatrix("000000000000", {}))
        self.assertIn("errore", admin_server.genera_datamatrix(self.C, {"size": "M L"}, sostituisci=True))

    @unittest.skipUnless(clg_datamatrix.GENERAZIONE_DISPONIBILE, "servono Pillow e zxing-cpp")
    def test_pannello_zip_dei_mancanti(self):
        with sqlite3.connect(DB) as cx:
            cx.execute("INSERT INTO codes (code, status, created_at) VALUES ('111222333444', 'valid', 1)")
        r = admin_server.datamatrix_mancanti()
        self.assertEqual((r.get("ok"), r["quanti"], r["saltati"]), (True, 2, []))
        z = zipfile.ZipFile(io.BytesIO(base64.b64decode(r["zip_b64"])))
        self.assertEqual(sorted(z.namelist()), ["111222333444.png", "111222333444.svg", self.C + ".png", self.C + ".svg"])
        self.assertEqual(query("SELECT COUNT(*) FROM codes WHERE payload_norm IS NULL"), [(0,)])
        self.assertEqual(verify_server.verdict("111222333444", "h", "111 222 333 444")[:2], ("genuine", "scan"))
        self.assertEqual(admin_server.datamatrix_mancanti(), {"ok": True, "quanti": 0})


class TestVerdetti(unittest.TestCase):
    C1, P1 = "739184173203", PAYLOAD_ESEMPIO
    C2, P2 = "169103536752", "L1S156100062S0051-V0024-L-99PROI20250017220-169 103 536 752"
    C3, P3 = "111222333444", "L1S156100062S0051-V0024-XL-99PROI20250017221-111 222 333 444"
    C4 = "555666777888"  # importato da testo: nessun barcode registrato

    def setUp(self):
        db_nuovo()
        with sqlite3.connect(DB) as cx:
            for code, status, p in ((self.C1, "valid", self.P1), (self.C2, "valid", self.P2),
                                    (self.C3, "revoked", self.P3), (self.C4, "valid", None)):
                cx.execute("INSERT INTO codes (code, status, created_at, payload, payload_norm) "
                           "VALUES (?,?,1,?,?)", (code, status, p, p))

    def test_payload_giusto(self):
        self.assertEqual(verify_server.verdict(self.C1, "h1", self.P1), ("genuine", "scan", self.C1, 1))

    def test_payload_di_un_altro_codice_registrato(self):
        # Il payload identifica la riga: il codice inviato non conta.
        self.assertEqual(verify_server.verdict(self.C1, "h1", self.P2), ("genuine", "scan", self.C2, 1))
        self.assertEqual(verify_server.verdict(self.C1, "h1", self.P3), ("fake", "scan", self.C3, 1))

    def test_payload_contraffatto_con_codice_in_lista(self):
        falso = "ALTRO-ARTICOLO-739 184 173 203"
        self.assertEqual(verify_server.verdict(self.C1, "h1", falso), ("fake", "scan", self.C1, 0))
        # E anche se il codice inviato e' un altro.
        self.assertEqual(verify_server.verdict("000000000001", "h1", falso), ("fake", "scan", self.C1, 0))
        # Un codice revocato con barcode registrato: falso comunque.
        self.assertEqual(verify_server.verdict(self.C3, "h1", "X-111 222 333 444"), ("fake", "scan", self.C3, 0))

    def test_codice_senza_barcode_registrato(self):
        # Caricato da testo (come i codici dimostrativi): non c'e' nessun
        # barcode emesso con cui confrontare, quindi scansionare l'etichetta
        # vale come digitare il codice (via scan, payload_ok 0). Prima dava
        # "fake" su un articolo autentico.
        self.assertEqual(verify_server.verdict(self.C4, "h1", "X-555 666 777 888"),
                         ("genuine", "scan", self.C4, 0))
        self.assertEqual(verify_server.verdict("000000000001", "h1", "ART-V1-M-ID1-555 666 777 888"),
                         ("genuine", "scan", self.C4, 0))
        # Le regole per codice valgono anche qui.
        with sqlite3.connect(DB) as cx:
            cx.execute("UPDATE codes SET status = 'suspicious' WHERE code = ?", (self.C4,))
        self.assertEqual(verify_server.verdict(self.C4, "h1", "X-555 666 777 888")[0], "suspicious")

    def test_qr_della_pagina(self):
        # Il QR del pezzo e' l'indirizzo della pagina (?clg=): non e' un
        # barcode contraffatto, nemmeno per un codice con il DataMatrix
        # registrato. Decide il codice nel QR, non quello inviato.
        qr = "https://certllogo.com/?clg=%s"
        self.assertEqual(verify_server.verdict(self.C1, "h1", qr % self.C1), ("genuine", "scan", self.C1, 0))
        self.assertEqual(verify_server.verdict(self.C4, "h1", qr % self.C4), ("genuine", "scan", self.C4, 0))
        self.assertEqual(verify_server.verdict(self.C3, "h1", qr % self.C3), ("fake", "scan", self.C3, 0))
        self.assertEqual(verify_server.verdict("000000000001", "h1", qr % "000000000001"),
                         ("not_found", "scan", "000000000001", 0))
        self.assertEqual(verify_server.verdict("000000000001", "h1", qr % self.C1), ("genuine", "scan", self.C1, 0))

    def test_candidato_estratto_dal_testo_grezzo(self):
        # La pagina estrae il codice dal testo cosi' com'e' letto: il doppio
        # spazio spezza il secondo gruppo e il codice e' il primo. Il server
        # deve decidere sullo stesso codice, non su quello che emergerebbe
        # dopo la normalizzazione dei bianchi.
        grezzo = "739 184 173 203 x 555  666 777 888"
        self.assertEqual(verify_server.extract_code(grezzo), self.C1)
        self.assertEqual(verify_server.extract_code(verify_server.normalize_payload(grezzo)), self.C4)
        self.assertEqual(verify_server.verdict(self.C1, "h1", grezzo), ("fake", "scan", self.C1, 0))

    def test_payload_sconosciuto_con_codice_sconosciuto(self):
        self.assertEqual(verify_server.verdict("000000000001", "h1", "X-000 000 000 001"),
                         ("not_found", "scan", "000000000001", 0))
        # Payload senza nessun codice dentro: not_found sul codice inviato.
        self.assertEqual(verify_server.verdict("000000000002", "h1", "solo testo"),
                         ("not_found", "scan", "000000000002", 0))

    def test_normalizzazione_degli_spazi(self):
        # A verdict arriva il testo grezzo: il confronto con payload_norm non
        # dipende da come il lettore rende i bianchi.
        grezzo = self.P1.replace(" ", "  ") + "\n"
        self.assertEqual(verify_server.verdict(self.C1, "h1", grezzo), ("genuine", "scan", self.C1, 1))
        p = verify_server.normalize_payload(grezzo)
        self.assertEqual(verify_server.verdict(self.C1, "h1", p)[0], "genuine")

    def test_senza_scan_come_prima(self):
        self.assertEqual(verify_server.verdict(self.C1, "h1"), ("genuine", "code", self.C1, None))
        self.assertEqual(verify_server.verdict(self.C3, "h1"), ("fake", "code", self.C3, None))
        self.assertEqual(verify_server.verdict("000000000001", "h1"), ("not_found", "code", "000000000001", None))

    def test_troppi_dispositivi_anche_con_scan(self):
        vecchio = verify_server.DUP_LIMIT
        verify_server.DUP_LIMIT = 2
        try:
            for h in ("a", "b", "c"):
                verify_server.log_check(self.C1, "genuine", h, None, 1, 1)
            self.assertEqual(verify_server.verdict(self.C1, "d", self.P1)[0], "suspicious")
            self.assertEqual(verify_server.verdict(self.C1, "a", self.P1)[0], "suspicious")
        finally:
            verify_server.DUP_LIMIT = vecchio


class TestVerifiche(unittest.TestCase):
    """Il registro delle verifiche, dal pannello (funzione e HTTP) e da
    clgadmin: dalla piu' recente, con etichette, filtro e pagine, senza
    dati personali."""

    def setUp(self):
        db_nuovo()
        verify_server.log_check("678104772975", "genuine", "h1",
                                json.dumps({"when": "after", "where": "gift", "place": ""}), 0, None)
        verify_server.log_check("678104772975", "genuine", "h2",
                                json.dumps({"when": "before", "where": "store", "code_sent": "739184173203"}), 1, 1)
        verify_server.log_check("111222333444", "fake", "h3", "non json", 1, 0)
        verify_server.log_check("000000000001", "not_found", None, None, 0, None)

    def test_pannello_elenco(self):
        s = admin_server.elenco_verifiche()
        self.assertEqual((s["totale"], len(s["righe"]), s["da"], s["quanti"]), (4, 4, 0, 50))
        r0, r1, r2, r3 = s["righe"]  # dalla piu' recente
        self.assertEqual((r0["code"], r0["esito"], r0["scan"], r0["dm"], r0["acquisto"], r0["dove"]),
                         ("000000000001", "not_found", False, None, "", ""))
        self.assertEqual((r1["code"], r1["esito"], r1["scan"], r1["dm"], r1["acquisto"]),
                         ("111222333444", "fake", True, False, ""))
        self.assertEqual((r2["scan"], r2["dm"], r2["acquisto"], r2["dove"], r2["codice_inviato"]),
                         (True, True, "prima dell'acquisto", "in negozio", "739184173203"))
        self.assertEqual((r3["scan"], r3["dm"], r3["acquisto"], r3["dove"], r3["codice_inviato"]),
                         (False, None, "dopo l'acquisto", "regalo", ""))
        self.assertTrue(all(isinstance(r["ts"], int) and abs(r["ts"] - time.time()) < 60 for r in s["righe"]))
        self.assertTrue(all("ip_hash" not in r and "ip" not in r for r in s["righe"]))
        # Filtro per codice (anche parziale, con gli spazi) e pagine.
        self.assertEqual([r["code"] for r in admin_server.elenco_verifiche("6781")["righe"]],
                         ["678104772975", "678104772975"])
        self.assertEqual(admin_server.elenco_verifiche("678 104 772 975")["totale"], 2)
        self.assertEqual(admin_server.elenco_verifiche("999")["righe"], [])
        p = admin_server.elenco_verifiche("", 1, 2)
        self.assertEqual(([r["code"] for r in p["righe"]], p["totale"], p["da"], p["quanti"]),
                         (["111222333444", "678104772975"], 4, 1, 2))

    def test_clgadmin_verifiche(self):
        def esegui(**kw):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                clg_import.cmd_verifiche(Namespace(db=DB, codice=kw.get("codice"), ultime=kw.get("ultime", 20)))
            return out.getvalue()
        o = esegui()
        self.assertIn("ultime 4 di 4 verifiche (ora italiana)", o)
        righe = o.strip().splitlines()[2:]
        self.assertEqual(len(righe), 4)
        self.assertRegex(righe[0], r"^\d\d/\d\d/\d{4} \d\d:\d\d  000000000001  non trovato  digitato\s*$")
        self.assertRegex(righe[1], r"111222333444\s+falso\s+scansione\s+non registrato\s*$")
        self.assertRegex(righe[2], r"678104772975\s+autentico\s+scansione\s+riconosciuto\s+prima dell'acquisto / in negozio$")
        self.assertRegex(righe[3], r"678104772975\s+autentico\s+digitato\s+dopo l'acquisto / regalo$")
        import datetime
        import zoneinfo
        ts = admin_server.elenco_verifiche()["righe"][0]["ts"]
        attesa = datetime.datetime.fromtimestamp(ts, zoneinfo.ZoneInfo("Europe/Rome")).strftime("%d/%m/%Y %H:%M")
        self.assertTrue(righe[0].startswith(attesa), righe[0])
        self.assertIn("ultime 1 di 1 verifiche per codici che contengono 1112", esegui(codice="1112"))
        self.assertEqual(esegui(codice="999").strip(), "nessuna verifica per codici che contengono 999")
        self.assertIn("ultime 2 di 4 verifiche", esegui(ultime=2))

    def test_http(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), admin_server.Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        try:
            with urllib.request.urlopen(base + "/pannello/api/verifiche?q=6781&da=0", timeout=5) as r:
                s = json.loads(r.read())
                self.assertEqual((r.status, s["totale"], [x["code"] for x in s["righe"]]),
                                 (200, 2, ["678104772975", "678104772975"]))
            with urllib.request.urlopen(base + "/pannello/api/verifiche?da=abc", timeout=5) as r:
                self.assertEqual(json.loads(r.read())["totale"], 4)
            with urllib.request.urlopen(base + "/pannello/", timeout=5) as r:
                html = r.read().decode("utf-8")
            self.assertIn("Ultime verifiche", html)
            self.assertIn('id="tab-ver"', html)
        finally:
            srv.shutdown()
            srv.server_close()


class TestServerHTTP(unittest.TestCase):
    """Il servizio vero, su una porta libera: contratto della richiesta e
    colonne nuove nello storico."""

    @classmethod
    def setUpClass(cls):
        db_nuovo()
        with sqlite3.connect(DB) as cx:
            cx.execute("INSERT INTO codes (code, status, created_at, payload, payload_norm) VALUES "
                       "('739184173203','valid',1,?,?)", (PAYLOAD_ESEMPIO, PAYLOAD_ESEMPIO))
            cx.execute("INSERT INTO codes (code, status, created_at, payload, payload_norm) VALUES "
                       "('169103536752','valid',1,'P2','P2')")
            # Come i codici dimostrativi o una lista da txt: nessun barcode.
            cx.execute("INSERT INTO codes (code, status, created_at) VALUES ('123456789012','valid',1)")
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), verify_server.Handler)
        cls.srv.daemon_threads = True
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = "http://127.0.0.1:%d/api/verify" % cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def post(self, corpo, ip="10.0.0.1"):
        req = urllib.request.Request(self.url, data=json.dumps(corpo).encode(),
                                     headers={"Content-Type": "application/json",
                                              "X-Forwarded-For": ip}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def ultimo_check(self):
        return query("SELECT code, outcome, scanned, payload_ok, ctx FROM checks ORDER BY id DESC LIMIT 1")[0]

    def test_scan_giusto(self):
        st, r = self.post({"code": "739184173203", "scan": {"payload": PAYLOAD_ESEMPIO, "format": "data_matrix"},
                           "context": {"when": "x"}})
        self.assertEqual((st, r), (200, {"outcome": "genuine", "via": "scan"}))
        self.assertEqual(self.ultimo_check(), ("739184173203", "genuine", 1, 1, '{"when": "x"}'))

    def test_scan_contraffatto(self):
        st, r = self.post({"code": "739184173203", "scan": {"payload": "X-739 184 173 203", "format": "qr_code"}})
        self.assertEqual((st, r), (200, {"outcome": "fake", "via": "scan"}))
        self.assertEqual(self.ultimo_check()[:4], ("739184173203", "fake", 1, 0))

    def test_scan_di_codice_senza_barcode_registrato(self):
        # Il DataMatrix o il QR ?clg= di un codice caricato da txt/csv: vale
        # come il codice digitato, non e' un falso.
        for payload, fmt in (("ART-V1-M-ID1-123 456 789 012", "data_matrix"),
                             ("https://certllogo.com/?clg=123456789012", "qr_code")):
            st, r = self.post({"code": "123456789012", "scan": {"payload": payload, "format": fmt}})
            self.assertEqual((st, r), (200, {"outcome": "genuine", "via": "scan"}), payload)
            self.assertEqual(self.ultimo_check()[:4], ("123456789012", "genuine", 1, 0))

    def test_scan_qr_della_pagina_con_barcode_registrato(self):
        st, r = self.post({"code": "739184173203",
                           "scan": {"payload": "https://certllogo.com/?clg=739184173203", "format": "qr_code"}})
        self.assertEqual((st, r), (200, {"outcome": "genuine", "via": "scan"}))
        self.assertEqual(self.ultimo_check()[:4], ("739184173203", "genuine", 1, 0))

    def test_candidato_dal_testo_grezzo(self):
        # Corpo identico a quello della pagina: code e' quello che lei ha
        # estratto dal testo grezzo (il doppio spazio spezza il secondo
        # gruppo). Il server decide sullo stesso codice, che ha un barcode
        # registrato diverso: falso. Estraendo dal testo normalizzato avrebbe
        # deciso su 123456789012 (genuine), un codice che la pagina non ha visto.
        grezzo = "739 184 173 203 x 123  456 789 012"
        st, r = self.post({"code": "739184173203", "scan": {"payload": grezzo, "format": "data_matrix"}})
        self.assertEqual((st, r), (200, {"outcome": "fake", "via": "scan"}))
        self.assertEqual(self.ultimo_check()[:4], ("739184173203", "fake", 1, 0))

    def test_scan_di_altra_riga_registra_il_codice_inviato(self):
        st, r = self.post({"code": "739184173203", "scan": {"payload": "P2", "format": "qr_code"}, "context": {}})
        self.assertEqual((st, r), (200, {"outcome": "genuine", "via": "scan"}))
        code, _, scanned, ok, ctx = self.ultimo_check()
        self.assertEqual((code, scanned, ok), ("169103536752", 1, 1))
        self.assertEqual(json.loads(ctx)["code_sent"], "739184173203")

    def test_senza_scan(self):
        st, r = self.post({"code": "739 184 173 203", "scan": None, "context": {"when": "x"}})
        self.assertEqual((st, r), (200, {"outcome": "genuine", "via": "code"}))
        self.assertEqual(self.ultimo_check(), ("739184173203", "genuine", 0, None, '{"when": "x"}'))
        st, r = self.post({"code": "000000000001"})
        self.assertEqual(r, {"outcome": "not_found", "via": "code"})

    def test_scan_ignorato_se_vuoto_o_troppo_lungo(self):
        st, r = self.post({"code": "739184173203", "scan": {"payload": "   "}})
        self.assertEqual(r, {"outcome": "genuine", "via": "code"})
        st, r = self.post({"code": "739184173203", "scan": {"payload": "x" * 600}})
        self.assertEqual(r, {"outcome": "genuine", "via": "code"})
        st, r = self.post({"code": "739184173203", "scan": "non un oggetto"})
        self.assertEqual(r, {"outcome": "genuine", "via": "code"})

    def test_codice_non_valido(self):
        st, r = self.post({"code": "12", "scan": {"payload": PAYLOAD_ESEMPIO}})
        self.assertEqual((st, r), (200, {"outcome": "invalid"}))
        st, r = self.post({"code": None})
        self.assertEqual(r, {"outcome": "invalid"})
        # Cifre a larghezza piena: non sono un codice.
        st, r = self.post({"code": "\uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18\uff19\uff10\uff11\uff12"})
        self.assertEqual(r, {"outcome": "invalid"})


class MailgunFinto:
    """Al posto di api.mailgun.net: un http.server locale che registra ogni
    richiesta (percorso, intestazioni, campi del modulo) e risponde con lo
    stato impostato in .stato (200 come Mailgun, 500 per simulare un guasto)."""

    def __init__(self):
        finto = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                corpo = self.rfile.read(n).decode()
                finto.richieste.append({
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "content_type": self.headers.get("Content-Type"),
                    "form": {k: v[0] for k, v in
                             urllib.parse.parse_qs(corpo, keep_blank_values=True).items()},
                })
                if finto.stato == 200:
                    body = json.dumps({"id": "<x@finto>", "message": "Queued. Thank you."}).encode()
                else:
                    body = json.dumps({"message": "guasto simulato"}).encode()
                self.send_response(finto.stato)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.richieste, self.stato = [], 200
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d/v3" % self.srv.server_address[1]

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()

    @property
    def ultima(self):
        return self.richieste[-1]

    def codice(self):
        """Il codice a 6 cifre nel testo dell'ultima email."""
        m = re.search(r"(?<!\d)(\d{6})(?!\d)", self.ultima["form"]["text"], re.ASCII)
        return m.group(1) if m else None


def porta_chiusa():
    """Una porta su cui nessuno ascolta (per simulare Mailgun irraggiungibile)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestMockValidation(unittest.TestCase):
    """MOCK_VALIDATION (solo sviluppo): il servizio vero su una porta libera,
    con la lista codici vuota come in sviluppo, piu' un solo codice revocato
    con il suo barcode registrato (senza mock sarebbe un falso). La richiesta
    si legge come in produzione, ma l'esito e' sempre autentico."""

    @classmethod
    def setUpClass(cls):
        db_nuovo()
        with sqlite3.connect(DB) as cx:
            cx.execute("INSERT INTO codes (code, status, created_at, payload, payload_norm) VALUES "
                       "('739184173203','revoked',1,?,?)", (PAYLOAD_ESEMPIO, PAYLOAD_ESEMPIO))
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), verify_server.Handler)
        cls.srv.daemon_threads = True
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        # Il flag si legge a ogni richiesta: basta cambiarlo sul modulo.
        self.prima = verify_server.MOCK_VALIDATION
        verify_server.MOCK_VALIDATION = True

    def tearDown(self):
        verify_server.MOCK_VALIDATION = self.prima

    def post(self, corpo):
        req = urllib.request.Request(self.base + "/api/verify", data=json.dumps(corpo).encode(),
                                     headers={"Content-Type": "application/json",
                                              "X-Forwarded-For": "10.0.0.9"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def health(self):
        with urllib.request.urlopen(self.base + "/api/health", timeout=5) as r:
            return json.loads(r.read())

    def ultimo_check(self):
        code, outcome, scanned, payload_ok, ctx = query(
            "SELECT code, outcome, scanned, payload_ok, ctx FROM checks ORDER BY id DESC LIMIT 1")[0]
        return code, outcome, scanned, payload_ok, json.loads(ctx) if ctx else None

    def conta_check(self):
        return query("SELECT COUNT(*) FROM checks")[0][0]

    def test_codice_digitato_non_in_lista(self):
        st, r = self.post({"code": "555666777888", "scan": None, "context": {"when": "x"}})
        self.assertEqual((st, r), (200, {"outcome": "genuine", "via": "code"}))
        self.assertEqual(self.ultimo_check(),
                         ("555666777888", "genuine", 0, None, {"when": "x", "mock": True}))

    def test_scan_non_in_lista(self):
        st, r = self.post({"code": "555666777888",
                           "scan": {"payload": "ART-V1-M-ID1-555 666 777 888", "format": "data_matrix"}})
        self.assertEqual((st, r), (200, {"outcome": "genuine", "via": "scan"}))
        # payload_ok None: nessun barcode e' stato confrontato.
        self.assertEqual(self.ultimo_check(), ("555666777888", "genuine", 1, None, {"mock": True}))

    def test_il_codice_si_estrae_dal_payload(self):
        # Il parsing lato Python gira come in produzione: si decide sul codice
        # dentro al payload, e quello mandato dalla pagina resta nel contesto.
        st, r = self.post({"code": "111222333444",
                           "scan": {"payload": "https://certllogo.com/?clg=555666777888", "format": "qr_code"}})
        self.assertEqual((st, r), (200, {"outcome": "genuine", "via": "scan"}))
        self.assertEqual(self.ultimo_check(),
                         ("555666777888", "genuine", 1, None, {"code_sent": "111222333444", "mock": True}))

    def test_anche_un_falso_risulta_autentico(self):
        # Codice revocato e DataMatrix diverso da quello emesso: un falso in
        # produzione, autentico col mock. Spegnendo il flag torna falso.
        corpo = {"code": "739184173203", "scan": {"payload": "X-739 184 173 203", "format": "data_matrix"}}
        self.assertEqual(self.post(corpo), (200, {"outcome": "genuine", "via": "scan"}))
        verify_server.MOCK_VALIDATION = False
        self.assertEqual(self.post(corpo), (200, {"outcome": "fake", "via": "scan"}))

    def test_input_malformato_resta_invalid(self):
        # La lettura non cambia: senza un codice a 12 cifre nessun esito, e
        # niente nel registro.
        prima = self.conta_check()
        self.assertEqual(self.post({"code": "12345"}), (200, {"outcome": "invalid"}))
        self.assertEqual(self.post({"code": None}), (200, {"outcome": "invalid"}))
        self.assertEqual(self.post(["non", "un", "oggetto"]), (400, {"outcome": "invalid"}))
        self.assertEqual(self.conta_check(), prima)

    def test_health_lo_dichiara(self):
        self.assertEqual(self.health(), {"ok": True, "mock_validation": True})
        verify_server.MOCK_VALIDATION = False
        self.assertEqual(self.health(), {"ok": True})

    def test_marcatore_dalla_pagina_scartato(self):
        # Senza mock un "mock" mandato dalla pagina non entra nel registro:
        # il marcatore resta affidabile per ripulire le righe di prova.
        verify_server.MOCK_VALIDATION = False
        self.post({"code": "739184173203", "context": {"when": "x", "mock": True}})
        self.assertEqual(self.ultimo_check()[4], {"when": "x"})

    def test_variabile_ambiente(self):
        for valore, atteso in ((None, False), ("", False), ("0", False), ("no", False),
                               ("1", True), ("true", True), ("ON", True), (" yes ", True)):
            env = dict(os.environ)
            env.pop("CLG_MOCK_VALIDATION", None)
            if valore is not None:
                env["CLG_MOCK_VALIDATION"] = valore
            out = subprocess.run(
                [sys.executable, "-c", "import verify_server; print(verify_server.MOCK_VALIDATION)"],
                cwd=QUI, env=env, capture_output=True, text=True, check=True).stdout
            self.assertEqual(out.strip(), str(atteso), repr(valore))

    def test_spenta_nel_file(self):
        # Il flag non va mai committato acceso: in produzione ogni codice,
        # anche contraffatto, risulterebbe autentico.
        with open(os.path.join(QUI, "verify_server.py"), encoding="utf-8") as f:
            self.assertRegex(f.read(), r"(?m)^MOCK_VALIDATION = False$")


VAR_MAIL = ("MAILGUN_API_KEY", "MAILGUN_DOMAIN", "MAILGUN_API_BASE", "MAIL_FROM")


def salva_ambiente():
    return {n: os.environ.get(n) for n in VAR_MAIL}


def ripristina_ambiente(salvato):
    for n, v in salvato.items():
        if v is None:
            os.environ.pop(n, None)
        else:
            os.environ[n] = v


class TestOTP(unittest.TestCase):
    """Codice di verifica via email: il servizio vero su una porta libera, un
    Mailgun finto al posto di api.mailgun.net."""

    CHIAVE = "chiave-finta-solo-per-i-test"
    EMAIL = "mario.rossi@example.com"
    LIMITI = ("OTP_TTL", "OTP_MAX_ATTEMPTS", "OTP_RESEND_AFTER",
              "OTP_MAX_PER_EMAIL_HOUR", "OTP_MAX_PER_IP_HOUR")

    @classmethod
    def setUpClass(cls):
        db_nuovo()
        cls.ambiente = salva_ambiente()
        cls.mg = MailgunFinto()
        os.environ["MAILGUN_API_BASE"] = cls.mg.base
        os.environ["MAILGUN_DOMAIN"] = "certllogo.com"
        os.environ.pop("MAIL_FROM", None)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), verify_server.Handler)
        cls.srv.daemon_threads = True
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]
        # Gli esiti vanno nel journal: qui sarebbero solo rumore.
        cls.log_vero = verify_server.log
        verify_server.log = lambda *a, **k: None

    @classmethod
    def tearDownClass(cls):
        verify_server.log = cls.log_vero
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.mg.stop()
        ripristina_ambiente(cls.ambiente)

    def setUp(self):
        with sqlite3.connect(DB) as cx:
            cx.execute("DELETE FROM otp")
        self.mg.richieste.clear()
        self.mg.stato = 200
        os.environ["MAILGUN_API_KEY"] = self.CHIAVE
        os.environ["MAILGUN_API_BASE"] = self.mg.base
        self.limiti = {n: getattr(verify_server, n) for n in self.LIMITI}

    def tearDown(self):
        for n, v in self.limiti.items():
            setattr(verify_server, n, v)

    def post(self, path, corpo=None, ip="10.0.0.1", raw=None):
        dati = raw if raw is not None else json.dumps(corpo).encode()
        req = urllib.request.Request(self.base + path, data=dati,
                                     headers={"Content-Type": "application/json",
                                              "X-Forwarded-For": ip}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def invia(self, email=EMAIL, ip="10.0.0.1", lang="it"):
        return self.post("/api/otp/invia", {"email": email, "lang": lang}, ip)

    def verifica(self, code, email=EMAIL, ip="10.0.0.1"):
        return self.post("/api/otp/verifica", {"email": email, "code": code}, ip)

    def riga(self, email=EMAIL):
        r = query("SELECT attempts, sends, created_at, expires_at, first_send_at, ip_hash "
                  "FROM otp WHERE email_hash = ?", (verify_server.hash_email(email),))
        return dict(zip(("attempts", "sends", "created_at", "expires_at", "first_send_at", "ip_hash"),
                        r[0])) if r else None

    @staticmethod
    def sbagliato(code):
        return "%06d" % ((int(code) + 1) % 1000000)

    def test_invio_ok(self):
        st, r = self.invia()
        self.assertEqual((st, r), (200, {"ok": True, "ttl": 600, "retry_in": 30}))
        self.assertEqual(len(self.mg.richieste), 1)
        rq = self.mg.ultima
        self.assertEqual(rq["path"], "/v3/certllogo.com/messages")
        self.assertEqual(rq["auth"], "Basic " + base64.b64encode(b"api:" + self.CHIAVE.encode()).decode())
        self.assertTrue(rq["content_type"].startswith("application/x-www-form-urlencoded"))
        f = rq["form"]
        self.assertEqual(f["from"], "Stone Island Autenticazione <verifica@certllogo.com>")
        self.assertEqual(f["to"], self.EMAIL)
        self.assertEqual(f["o:tracking"], "no")
        code = self.mg.codice()
        self.assertIsNotNone(code)
        self.assertRegex(code, r"^[0-9]{6}$")
        self.assertEqual(f["subject"], "Il tuo codice di verifica: " + code)
        self.assertEqual(f["text"], "Il tuo codice per la verifica dell'autenticit\u00e0 \u00e8 %s. Vale 10 minuti. "
                                    "Se non l'hai richiesto tu, ignora questa email." % code)
        riga = self.riga()
        self.assertEqual((riga["attempts"], riga["sends"]), (0, 1))
        self.assertEqual(riga["expires_at"] - riga["created_at"], 600)
        self.assertEqual(riga["ip_hash"], verify_server.hash_ip("10.0.0.1"))

    def test_invio_in_inglese(self):
        st, r = self.invia(lang="en")
        self.assertEqual(st, 200)
        code = self.mg.codice()
        self.assertEqual(self.mg.ultima["form"]["subject"], "Your verification code: " + code)
        self.assertIn("valid for 10 minutes", self.mg.ultima["form"]["text"])
        # Lingua sconosciuta: italiano.
        with sqlite3.connect(DB) as cx:
            cx.execute("DELETE FROM otp")
        self.invia(lang="de")
        self.assertTrue(self.mg.ultima["form"]["subject"].startswith("Il tuo codice"))

    def test_email_non_valida(self):
        for email in ("", "mario", "mario@", "@example.com", "mario@example", "ma rio@example.com",
                      "a@b." + "c" * 251, None, 12, ["a@b.cd"]):  # 255 caratteri: uno di troppo
            with self.subTest(email=email):
                st, r = self.post("/api/otp/invia", {"email": email, "lang": "it"})
                self.assertEqual((st, r), (400, {"error": "invalid_email"}))
        self.assertEqual(self.mg.richieste, [])
        self.assertEqual(query("SELECT COUNT(*) FROM otp"), [(0,)])
        # Anche la verifica pretende un indirizzo e un codice ben formati.
        self.assertEqual(self.verifica("123456", email="mario")[1], {"error": "invalid_email"})
        self.assertEqual(self.verifica("12")[1], {"error": "invalid_code"})
        self.assertEqual(self.verifica(123456)[1], {"error": "invalid_code"})
        self.assertEqual(self.verifica("\uff11\uff12\uff13\uff14\uff15\uff16")[1], {"error": "invalid_code"})

    def test_non_configurato(self):
        os.environ["MAILGUN_API_KEY"] = ""
        self.assertEqual(self.invia(), (503, {"error": "not_configured"}))
        del os.environ["MAILGUN_API_KEY"]
        self.assertEqual(self.invia(), (503, {"error": "not_configured"}))
        # Modulo di invio assente (installazione incompleta): stesso esito.
        os.environ["MAILGUN_API_KEY"] = self.CHIAVE
        modulo = verify_server.clg_mail
        verify_server.clg_mail = None
        try:
            self.assertEqual(self.invia(), (503, {"error": "not_configured"}))
        finally:
            verify_server.clg_mail = modulo
        self.assertEqual(self.mg.richieste, [])
        self.assertIsNone(self.riga())
        # Un indirizzo non valido viene detto prima della configurazione.
        os.environ["MAILGUN_API_KEY"] = ""
        self.assertEqual(self.invia(email="x")[1], {"error": "invalid_email"})

    def test_troppo_presto(self):
        self.assertEqual(self.invia()[0], 200)
        code = self.mg.codice()
        st, r = self.invia()
        self.assertEqual(st, 429)
        self.assertEqual(r["error"], "too_soon")
        self.assertTrue(1 <= r["retry_in"] <= 30, r)
        self.assertEqual(len(self.mg.richieste), 1)
        self.assertEqual(self.riga()["sends"], 1)
        # Il codice gia' inviato vale ancora.
        self.assertEqual(self.verifica(code), (200, {"ok": True}))

    def test_maiuscole_e_spazi_sono_lo_stesso_indirizzo(self):
        self.assertEqual(self.invia(email="  Mario.Rossi@Example.COM ")[0], 200)
        self.assertEqual(self.mg.ultima["form"]["to"], "Mario.Rossi@Example.COM")
        self.assertEqual(self.invia()[1]["error"], "too_soon")
        self.assertEqual(query("SELECT COUNT(*) FROM otp"), [(1,)])
        # E il codice si verifica anche scrivendo l'indirizzo in un altro modo.
        self.assertEqual(self.verifica(self.mg.codice(), email="MARIO.ROSSI@example.com"), (200, {"ok": True}))

    def test_troppi_per_indirizzo(self):
        verify_server.OTP_RESEND_AFTER = 0
        verify_server.OTP_MAX_PER_EMAIL_HOUR = 3
        for _ in range(3):
            self.assertEqual(self.invia()[0], 200)
        self.assertEqual(self.invia(), (429, {"error": "too_many"}))
        self.assertEqual(len(self.mg.richieste), 3)
        self.assertEqual(self.riga()["sends"], 3)
        # Un altro indirizzo non c'entra.
        self.assertEqual(self.invia(email="altra@example.com")[0], 200)
        # Passata l'ora dal primo invio il contatore riparte.
        with sqlite3.connect(DB) as cx:
            cx.execute("UPDATE otp SET first_send_at = first_send_at - 3601 WHERE email_hash = ?",
                       (verify_server.hash_email(self.EMAIL),))
        self.assertEqual(self.invia()[0], 200)
        self.assertEqual(self.riga()["sends"], 1)

    def test_troppi_per_ip(self):
        verify_server.OTP_MAX_PER_IP_HOUR = 3
        for i in range(3):
            self.assertEqual(self.invia(email="utente%d@example.com" % i, ip="10.9.9.9")[0], 200)
        self.assertEqual(self.invia(email="utente3@example.com", ip="10.9.9.9"), (429, {"error": "too_many"}))
        self.assertIsNone(self.riga("utente3@example.com"))
        self.assertEqual(len(self.mg.richieste), 3)
        # Da un altro indirizzo IP si puo'.
        self.assertEqual(self.invia(email="utente3@example.com", ip="10.9.9.10")[0], 200)
        # I reinvii contano come invii, non come indirizzi.
        verify_server.OTP_RESEND_AFTER = 0
        verify_server.OTP_MAX_PER_IP_HOUR = 4
        self.assertEqual(self.invia(email="utente0@example.com", ip="10.9.9.9")[0], 200)  # 4 invii
        self.assertEqual(self.invia(email="utente4@example.com", ip="10.9.9.9")[1], {"error": "too_many"})

    def test_invio_fallito_non_conta(self):
        # Indirizzo nuovo: Mailgun risponde 500, nessuna riga resta e si puo'
        # riprovare subito (niente too_soon).
        self.mg.stato = 500
        self.assertEqual(self.invia(), (503, {"error": "send_failed"}))
        self.assertIsNone(self.riga())
        self.mg.stato = 200
        self.assertEqual(self.invia()[0], 200)
        code = self.mg.codice()
        # Indirizzo con un codice gia' valido: il tentativo fallito non tocca
        # ne' il contatore ne' il codice precedente, che vale ancora.
        verify_server.OTP_RESEND_AFTER = 0
        self.mg.stato = 500
        self.assertEqual(self.invia(), (503, {"error": "send_failed"}))
        self.assertEqual((self.riga()["sends"], self.riga()["attempts"]), (1, 0))
        self.assertEqual(self.verifica(code), (200, {"ok": True}))
        # Mailgun irraggiungibile (connessione rifiutata): stesso esito.
        self.mg.stato = 200
        os.environ["MAILGUN_API_BASE"] = "http://127.0.0.1:%d/v3" % porta_chiusa()
        self.assertEqual(self.invia(), (503, {"error": "send_failed"}))
        self.assertIsNone(self.riga())

    def test_verifica_giusta(self):
        self.invia()
        code = self.mg.codice()
        self.assertEqual(self.verifica(code), (200, {"ok": True}))
        # La riga se ne va: un secondo uso dello stesso codice non passa.
        self.assertIsNone(self.riga())
        self.assertEqual(self.verifica(code), (200, {"ok": False, "reason": "expired"}))

    def test_verifica_sbagliata_poi_bloccata(self):
        verify_server.OTP_MAX_ATTEMPTS = 3
        self.invia()
        code = self.mg.codice()
        sbagliato = self.sbagliato(code)
        for left in (2, 1, 0):
            self.assertEqual(self.verifica(sbagliato), (200, {"ok": False, "reason": "wrong", "left": left}))
        self.assertEqual(self.riga()["attempts"], 3)
        self.assertEqual(self.verifica(sbagliato), (200, {"ok": False, "reason": "locked"}))
        # Bloccato anche con il codice giusto: serve un codice nuovo.
        self.assertEqual(self.verifica(code), (200, {"ok": False, "reason": "locked"}))
        verify_server.OTP_RESEND_AFTER = 0
        self.assertEqual(self.invia()[0], 200)
        self.assertEqual(self.riga()["attempts"], 0)
        self.assertEqual(self.verifica(self.mg.codice()), (200, {"ok": True}))

    def test_verifica_scaduta(self):
        # Nessun codice mai chiesto: per la pagina e' come scaduto.
        self.assertEqual(self.verifica("123456"), (200, {"ok": False, "reason": "expired"}))
        self.invia()
        code = self.mg.codice()
        with sqlite3.connect(DB) as cx:
            cx.execute("UPDATE otp SET expires_at = ?", (int(verify_server.time.time()) - 1,))
        self.assertEqual(self.verifica(code), (200, {"ok": False, "reason": "expired"}))
        self.assertIsNone(self.riga())  # la riga scaduta viene tolta
        # Con OTP_TTL a zero il codice nasce gia' scaduto.
        verify_server.OTP_TTL = 0
        verify_server.OTP_RESEND_AFTER = 0
        st, r = self.invia()
        self.assertEqual((st, r["ttl"]), (200, 0))
        self.assertEqual(self.verifica(self.mg.codice())[1], {"ok": False, "reason": "expired"})

    def test_pulizia_righe_vecchie(self):
        now = int(verify_server.time.time())
        with sqlite3.connect(DB) as cx:
            for nome, scad in (("vecchia", now - 3601), ("recente", now - 10)):
                cx.execute("INSERT INTO otp (email_hash, code_hash, created_at, expires_at, first_send_at) "
                           "VALUES (?,?,?,?,?)", (nome, "x", scad - 600, scad, scad - 600))
        self.assertEqual(self.invia()[0], 200)
        self.assertEqual(query("SELECT email_hash FROM otp WHERE email_hash IN ('vecchia','recente')"),
                         [("recente",)])
        # Anche una richiesta rifiutata (too_soon) fa pulizia.
        with sqlite3.connect(DB) as cx:
            cx.execute("INSERT INTO otp (email_hash, code_hash, created_at, expires_at, first_send_at) "
                       "VALUES ('vecchia2','x',1,?,1)", (now - 4000,))
        self.assertEqual(self.invia()[0], 429)
        self.assertEqual(query("SELECT COUNT(*) FROM otp WHERE email_hash = 'vecchia2'"), [(0,)])

    def test_niente_email_ne_codice_in_chiaro(self):
        self.invia(email="Mario.Rossi@Example.COM")
        code = self.mg.codice()
        dump = repr(query("SELECT * FROM otp")).lower()
        self.assertNotIn("mario", dump)
        self.assertNotIn("example", dump)
        self.assertNotIn(code, dump)
        # Le impronte dipendono dal sale e dall'indirizzo normalizzato.
        h = verify_server.hash_email("Mario.Rossi@Example.COM")
        self.assertEqual(h, verify_server.hash_email(" mario.rossi@example.com "))
        self.assertNotEqual(h, verify_server.hash_email("maria.rossi@example.com"))
        self.assertNotEqual(verify_server.hash_code(h, code), verify_server.hash_code("altro", code))
        self.assertIn(verify_server.hash_code(h, code), repr(query("SELECT code_hash FROM otp")))

    def test_codice_generato_con_secrets(self):
        codici = {verify_server.new_code() for _ in range(300)}
        for c in codici:
            self.assertRegex(c, r"^[0-9]{6}$")
        self.assertGreater(len(codici), 200)
        with open(os.path.join(QUI, "verify_server.py"), encoding="utf-8") as f:
            self.assertIn("secrets.randbelow", f.read())

    def test_corpo_troppo_grande_o_malformato(self):
        grande = json.dumps({"email": self.EMAIL, "lang": "it", "x": "a" * 2500}).encode()
        self.assertEqual(self.post("/api/otp/invia", raw=grande), (413, {"error": "too_large"}))
        self.assertEqual(self.post("/api/otp/verifica", raw=grande), (413, {"error": "too_large"}))
        for raw in (b"{", b"[1,2]", b'"x"', b""):
            with self.subTest(raw=raw):
                self.assertEqual(self.post("/api/otp/invia", raw=raw), (400, {"error": "bad_request"}))
        self.assertEqual(self.mg.richieste, [])
        self.assertEqual(self.post("/api/otp/altro", {"email": self.EMAIL})[0], 404)
        # /api/verify accetta ancora fino a 4 KB (contratto invariato).
        corpo = json.dumps({"code": "000000000001", "context": {"x": "a" * 3000}}).encode()
        self.assertEqual(self.post("/api/verify", raw=corpo), (200, {"outcome": "not_found", "via": "code"}))
        corpo = json.dumps({"code": "000000000001", "context": {"x": "a" * 5000}}).encode()
        self.assertEqual(self.post("/api/verify", raw=corpo), (400, {"outcome": "invalid"}))


class TestMailTest(unittest.TestCase):
    """clgadmin mail-test e la lettura di /etc/autenticatore/mail.env."""

    CHIAVE = "chiave-finta-di-mail-test"

    @classmethod
    def setUpClass(cls):
        cls.mg = MailgunFinto()

    @classmethod
    def tearDownClass(cls):
        cls.mg.stop()

    def setUp(self):
        self.ambiente = salva_ambiente()
        for n in VAR_MAIL:
            os.environ.pop(n, None)
        os.environ["MAILGUN_API_BASE"] = self.mg.base
        self.mg.richieste.clear()
        self.mg.stato = 200
        self.env_file = clg_mail.ENV_FILE
        clg_mail.ENV_FILE = os.path.join(TMP, "mail.env.assente")

    def tearDown(self):
        clg_mail.ENV_FILE = self.env_file
        ripristina_ambiente(self.ambiente)

    def mail_test(self, dest="prova@example.com"):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            clg_import.cmd_mail_test(Namespace(db=DB, destinatario=dest))
        return out.getvalue()

    def test_carica_env(self):
        percorso = os.path.join(TMP, "mail.env")
        with open(percorso, "w", encoding="utf-8") as f:
            f.write("# commento\n; altro commento\n\nMAILGUN_API_KEY = %s\n"
                    "MAIL_FROM=\"Prova <p@example.com>\"\nMAILGUN_DOMAIN='esempio.it'\n"
                    "riga senza uguale\nMAILGUN_API_BASE=http://gia.presente\n" % self.CHIAVE)
        os.environ["MAILGUN_API_BASE"] = "http://dall-ambiente"
        self.assertTrue(clg_mail.carica_env(percorso))
        cfg = clg_mail.config()
        self.assertEqual(cfg["api_key"], self.CHIAVE)
        self.assertEqual(cfg["mail_from"], "Prova <p@example.com>")
        self.assertEqual(cfg["domain"], "esempio.it")
        self.assertEqual(cfg["api_base"], "http://dall-ambiente")  # l'ambiente vince sul file
        self.assertFalse(clg_mail.carica_env(os.path.join(TMP, "non-esiste")))
        # Valori predefiniti quando il file non dice nulla.
        for n in VAR_MAIL:
            os.environ.pop(n, None)
        self.assertEqual(clg_mail.config(), {"api_key": "", "domain": "certllogo.com",
                                             "api_base": "https://api.mailgun.net/v3",
                                             "mail_from": "Stone Island Autenticazione <verifica@certllogo.com>"})
        self.assertFalse(clg_mail.configurato())

    def test_mail_test_legge_il_file_e_invia(self):
        clg_mail.ENV_FILE = os.path.join(TMP, "mail-test.env")
        with open(clg_mail.ENV_FILE, "w", encoding="utf-8") as f:
            f.write("MAILGUN_API_KEY=%s\nMAILGUN_DOMAIN=certllogo.com\n" % self.CHIAVE)
        out = self.mail_test("io@example.com")
        self.assertIn("inviata", out)
        self.assertNotIn(self.CHIAVE, out)
        rq = self.mg.ultima
        self.assertEqual(rq["path"], "/v3/certllogo.com/messages")
        self.assertEqual(rq["auth"], "Basic " + base64.b64encode(b"api:" + self.CHIAVE.encode()).decode())
        self.assertEqual(rq["form"]["to"], "io@example.com")
        self.assertEqual(rq["form"]["subject"], "Prova di invio dall'autenticatore")
        self.assertEqual(rq["form"]["o:tracking"], "no")

    def test_mail_test_senza_chiave(self):
        with self.assertRaises(SystemExit) as cm:
            self.mail_test()
        self.assertIn("MAILGUN_API_KEY non impostata", str(cm.exception))
        self.assertEqual(self.mg.richieste, [])

    def test_mail_test_fallito_non_mostra_la_chiave(self):
        os.environ["MAILGUN_API_KEY"] = self.CHIAVE
        self.mg.stato = 500
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            clg_import.cmd_mail_test(Namespace(db=DB, destinatario="io@example.com"))
        self.assertIn("invio NON riuscito: stato 500", str(cm.exception))
        self.assertNotIn(self.CHIAVE, str(cm.exception) + out.getvalue())
        # Irraggiungibile: errore di connessione, sempre senza chiave.
        os.environ["MAILGUN_API_BASE"] = "http://127.0.0.1:%d/v3" % porta_chiusa()
        with self.assertRaises(clg_mail.MailError) as cm:
            clg_mail.invia("io@example.com", "s", "t")
        self.assertIn("connessione", str(cm.exception))
        self.assertNotIn(self.CHIAVE, str(cm.exception))


if __name__ == "__main__":
    unittest.main()
