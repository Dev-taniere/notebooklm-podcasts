#!/usr/bin/env python3
"""Contrôle avant publication : aucun épisode n'entre dans un flux sans avoir été
transcrit, comparé à ses sources, puis confirmé.

  controle.py retenir  --flux SLUG --notebook NB --artefact ID [--titre T] [--source S]... [--essai]
  controle.py synchro                      retient les nouveaux audios des flux liés à un notebook
  controle.py lister                       épisodes en attente et ce qui leur manque
  controle.py transcrire ID                refait la transcription d'un épisode retenu
  controle.py publier  ID [--titre T]      vérifie tout et montre ce qui partirait (n'écrit rien)
  controle.py publier  ID [--titre T] --confirme      publie pour vrai
  controle.py rejeter  ID --raison "..."   sort l'épisode de l'attente sans le publier

Les audios en attente vivent HORS du dépôt (public) : ~/.cache/taniere/podcasts-en-attente/<ID>/
Seul `publier --confirme` écrit dans le dépôt, l'archive et git, et par chemins nommés
(jamais `git add -A`).
"""
import argparse, contextlib, fcntl, hashlib, json, os, re, shutil, subprocess, sys
from datetime import datetime

REPO = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
ATTENTE = os.environ.get("PODCASTS_ATTENTE", f"{HOME}/.cache/taniere/podcasts-en-attente")
TRAITES = os.environ.get("PODCASTS_TRAITES", f"{HOME}/.cache/taniere/podcasts-traites")
ARCHIVE = os.environ.get("PODCASTS_ARCHIVE", f"{HOME}/Dropbox/_TANIÈRE/TANIÈRE_ISABELLE/Podcasts")
TOKEN_FILE = f"{HOME}/.config/notebooklm-podcasts/gh_token"
# Avis facultatif, hors du dépôt : lancé quand un épisode vient d'être retenu.
AVIS = os.environ.get("PODCASTS_AVIS", f"{HOME}/.config/notebooklm-podcasts/apres-retenue.sh")

NLM = shutil.which("notebooklm") or f"{HOME}/.local/bin/notebooklm"
MW = shutil.which("mw") or f"{HOME}/.local/bin/mw"

ACCEPTES = {"exact", "acceptable"}
REFUSES = {"inexact", "introuvable"}
MIN_LIGNES = 5          # affirmations comparées, au minimum
MIN_MOTS_MINUTE = 60    # sous ce débit, la transcription est jugée incomplète
PERMIS = re.compile(r"^(audio/|episodes-[^/]+\.json$|feed[^/]*\.xml$)")


class Refus(Exception):
    pass


# ---------- utilitaires ----------

def maintenant():
    return datetime.now().astimezone().isoformat(timespec="seconds")

def lire(p, defaut=None):
    if not os.path.exists(p):
        return defaut
    with open(p, encoding="utf-8") as f:
        return json.load(f)

def ecrire(p, d):
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)

def sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()

def flux_tous():
    return lire(f"{REPO}/feeds.json", [])

def flux(slug):
    f = next((x for x in flux_tous() if x["slug"] == slug), None)
    if not f:
        raise Refus(f"Flux inconnu : {slug} (voir feeds.json)")
    return f

def publies():
    return {e["id"] for f in flux_tous() for e in lire(f"{REPO}/{f['episodes']}", []) or []}

def rejetes():
    if not os.path.isdir(TRAITES):
        return set()
    return {d for d in os.listdir(TRAITES) if os.path.exists(f"{TRAITES}/{d}/meta.json")}

def dossier(aid):
    """Dossier d'un épisode en attente ; accepte un début d'identifiant."""
    cand = [d for d in (os.listdir(ATTENTE) if os.path.isdir(ATTENTE) else [])
            if d.startswith(aid) and os.path.exists(f"{ATTENTE}/{d}/meta.json")]
    if len(cand) != 1:
        raise Refus(f"{len(cand)} épisode(s) en attente pour « {aid} ».")
    return f"{ATTENTE}/{cand[0]}"

def journal(action, meta, **extra):
    os.makedirs(ATTENTE, exist_ok=True)
    with open(f"{ATTENTE}/journal.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"id": meta["id"], "action": action, "quand": maintenant(),
                            "flux": meta["flux"], "titre": meta["titre"], **extra},
                           ensure_ascii=False) + "\n")

@contextlib.contextmanager
def verrou():
    os.makedirs(ATTENTE, exist_ok=True)
    with open(f"{ATTENTE}/.verrou", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield

def duree(p):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=noprint_wrappers=1:nokey=1", p],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0

def artefacts_audio(nb):
    r = subprocess.run([NLM, "artifact", "list", "-n", nb, "--json"],
                       capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        raise Refus(f"liste des artefacts : {(r.stderr or r.stdout).strip()[:200]}")
    d = json.loads(r.stdout)
    return [a for a in d.get("artifacts", []) if a.get("type_id") == "audio"]


# ---------- retenir ----------

GABARIT = """# Comparaison aux sources : {titre}

- Épisode : {id}
- Empreinte de la transcription : {empreinte}

Verdicts permis : Exact, Acceptable (arrondi ou raccourci qui ne change pas le sens),
Inexact, Introuvable (aucune source ne le dit). Une seule ligne Inexact ou Introuvable
bloque la publication. Relever au moins : chaque chiffre, chaque nom, qui a fait quoi,
et toute cause donnée comme certaine.

| Minute | Affirmation entendue | Source et phrase exacte | Verdict |
|---|---|---|---|
"""

def telecharger(d, meta):
    audio, part = f"{d}/audio.mp3", f"{d}/audio.part.mp3"
    if os.path.exists(part):
        os.remove(part)
    r = subprocess.run([NLM, "download", "audio", part, "--artifact", meta["id"],
                        "-n", meta["notebook"], "--force"],
                       capture_output=True, text=True, timeout=1800)
    if not os.path.exists(part) or os.path.getsize(part) == 0:
        raise Refus(f"téléchargement échoué : {(r.stderr or r.stdout).strip()[:200]}")
    os.replace(part, audio)
    meta.update(audio_sha256=sha(audio), duree_s=round(duree(audio)), etat="transcription à faire")
    ecrire(f"{d}/meta.json", meta)

def condenser(brut):
    """Sortie de MacWhisper (locuteur, minute, texte sur trois lignes) → « [mm:ss] texte »."""
    lignes, minute, mots = [], None, 0
    for l in (x.strip() for x in brut.splitlines()):
        if not l or re.fullmatch(r"Speaker \d+", l):
            continue
        if re.fullmatch(r"\d{1,2}(:\d{2}){1,2}", l):
            minute = l
            continue
        lignes.append(f"[{minute}] {l}" if minute else l)
        mots += len(l.split())
    return "\n".join(lignes), mots

def transcrire(d, meta):
    audio, txt = f"{d}/audio.mp3", f"{d}/transcription.txt"
    r = subprocess.run([MW, "transcribe", "--language", "fr", "--timestamps", audio],
                       capture_output=True, text=True, timeout=3600)
    texte, mots = condenser(r.stdout)
    minimum = int(MIN_MOTS_MINUTE * meta.get("duree_s", 0) / 60)
    if r.returncode != 0 or mots == 0 or mots < minimum:
        raise Refus(f"transcription échouée ou incomplète ({mots} mots, minimum {minimum}) : "
                    f"{r.stderr.strip()[-200:]}")
    with open(txt, "w", encoding="utf-8") as f:
        f.write(texte + "\n")
    meta.update(transcription_sha256=sha(txt), transcrit_audio_sha256=sha(audio),
                transcrit_le=maintenant(), mots=mots, etat="à comparer")
    ecrire(f"{d}/meta.json", meta)
    comp = f"{d}/comparaison.md"
    if os.path.exists(comp):   # une nouvelle transcription annule la comparaison précédente
        os.replace(comp, f"{d}/comparaison-{datetime.now():%Y%m%d-%H%M%S}.md")
    with open(comp, "w", encoding="utf-8") as f:
        f.write(GABARIT.format(titre=meta["titre"], id=meta["id"],
                               empreinte=meta["transcription_sha256"]))

def retenir(slug, nb, aid, titre, sources=(), description=None, essai=False, transcription=True):
    f = flux(slug)
    if not re.fullmatch(r"[0-9A-Za-z_-]{6,}", aid):
        raise Refus(f"Identifiant d'artefact inattendu : {aid}")
    if aid in publies() and not essai:
        raise Refus(f"{aid} est déjà publié.")
    d = f"{ATTENTE}/{aid}"
    meta = lire(f"{d}/meta.json")
    nouveau = meta is None
    if nouveau:
        os.makedirs(d, exist_ok=True)
        meta = {"id": aid, "flux": slug, "notebook": nb, "titre": titre or aid,
                "sources": list(sources), "description": description or f"{titre or aid}.",
                "retenu_le": maintenant(), "etat": "téléchargement à faire", "essai": essai}
        ecrire(f"{d}/meta.json", meta)      # l'état d'abord : un passage coupé reprend ici
        journal("retenu", meta)
    elif meta.get("essai") and not essai:   # un vrai passage reprend un épisode d'essai
        meta["essai"] = False
        ecrire(f"{d}/meta.json", meta)
    if meta["etat"] == "téléchargement à faire":
        telecharger(d, meta)
    if transcription and meta["etat"] == "transcription à faire":
        transcrire(d, meta)
    return d, nouveau

def prevenir():
    if os.path.exists(AVIS) and os.access(AVIS, os.X_OK):
        r = subprocess.run([AVIS], capture_output=True, text=True, timeout=180)
        print((r.stdout + r.stderr).strip())

def cmd_retenir(a):
    with verrou():
        d, _ = retenir(a.flux, a.notebook, a.artefact, a.titre, a.source or [], essai=a.essai)
    if not a.essai:
        prevenir()
    meta = lire(f"{d}/meta.json")
    print(f"\n⏸  Épisode RETENU, rien n'est publié : {meta['titre']}")
    print(f"   Transcription : {d}/transcription.txt ({meta['mots']} mots)")
    print(f"   À remplir     : {d}/comparaison.md")
    print(f"   Ensuite       : {REPO}/controle.py publier {meta['id']}   (montre, n'écrit rien)")

def cmd_synchro(_):
    retenus, erreurs = 0, 0
    pannes = (Refus, subprocess.TimeoutExpired, OSError, ValueError)
    with verrou():
        # 1. Retenir et télécharger. L'avis part avant la transcription, qui peut être longue.
        for f in flux_tous():
            nb = f.get("notebook_id")
            if f.get("manual") or not nb:
                print(f"  [{f['slug']}] flux manuel, synchro ignorée.")
                continue
            try:
                connus = publies() | rejetes()
                trouves = [x for x in artefacts_audio(nb)
                           if x.get("status") == "completed" and x["id"] not in connus]
            except pannes as ex:
                erreurs += 1
                print(f"  [{f['slug']}] {ex}")
                continue
            for x in trouves:
                try:
                    _, neuf = retenir(f["slug"], nb, x["id"], x["title"],
                                      description=f"{f['title']} — {x['title']}.", transcription=False)
                    retenus += neuf
                except pannes as ex:
                    erreurs += 1
                    print(f"  [{f['slug']}] {x['title']} : {ex}")
            print(f"  [{f['slug']}] {sum(m['flux'] == f['slug'] for m in en_attente())} "
                  "épisode(s) en attente de contrôle.")
        prevenir()
        # 2. Transcrire tout ce qui ne l'est pas, y compris ce qu'un passage a laissé en plan.
        for m in en_attente():
            if m["etat"] in ("téléchargement à faire", "transcription à faire") and not m.get("essai"):
                try:
                    retenir(m["flux"], m["notebook"], m["id"], m["titre"])
                    print(f"  transcrit : {m['titre']}")
                except pannes as ex:
                    erreurs += 1
                    print(f"  [{m['flux']}] {m['titre']} : {ex}")
    print(f"  {retenus} nouvel(eaux) épisode(s) retenu(s), {erreurs} erreur(s). "
          "Rien n'est publié par ce passage.")

def en_attente():
    if not os.path.isdir(ATTENTE):
        return []
    ms = [lire(f"{ATTENTE}/{d}/meta.json") for d in sorted(os.listdir(ATTENTE))]
    return [m for m in ms if m]

def cmd_lister(a):
    ms = en_attente()
    if a.json:
        print(json.dumps(ms, ensure_ascii=False, indent=2)); return
    if not ms:
        print("Aucun épisode en attente.")
    for m in ms:
        manques = controles(f"{ATTENTE}/{m['id']}", m)
        print(f"- {m['id']} [{m['flux']}] {m['titre']} ({m['etat']}{', essai' if m.get('essai') else ''})")
        for x in manques:
            print(f"    manque : {x}")

def cmd_transcrire(a):
    with verrou():
        d = dossier(a.id); meta = lire(f"{d}/meta.json")
        if not os.path.exists(f"{d}/audio.mp3"):
            telecharger(d, meta)
        transcrire(d, meta)
    print(f"Transcrit : {d}/transcription.txt ({meta['mots']} mots)")


# ---------- publier ----------

def lignes_comparaison(texte):
    lignes = []
    for l in texte.splitlines():
        l = l.strip()
        if not l.startswith("|") or re.fullmatch(r"[|\s:-]+", l):
            continue
        cellules = [c.strip() for c in re.split(r"(?<!\\)\|", l.strip("|"))]
        if cellules[-1].lower() == "verdict":
            continue
        lignes.append(cellules)
    return lignes

def controles(d, meta):
    """Liste de ce qui empêche la publication (vide = prêt à confirmer)."""
    m = []
    audio, txt, comp = f"{d}/audio.mp3", f"{d}/transcription.txt", f"{d}/comparaison.md"
    if meta.get("essai"):
        m.append("c'est un essai, il ne se publie pas")
    if not os.path.exists(audio):
        return m + ["audio absent"]
    if not os.path.exists(txt) or not meta.get("transcription_sha256"):
        return m + ["transcription absente"]
    if sha(txt) != meta["transcription_sha256"]:
        m.append("la transcription a été modifiée après coup")
    if sha(audio) != meta.get("transcrit_audio_sha256"):
        m.append("l'audio n'est pas celui qui a été transcrit")
    texte = open(comp, encoding="utf-8").read() if os.path.exists(comp) else ""
    if not texte:
        return m + ["comparaison.md absent"]
    if meta["transcription_sha256"] not in texte:
        m.append("comparaison.md porte sur une autre transcription")
    lignes = lignes_comparaison(texte)
    if len(lignes) < MIN_LIGNES:
        m.append(f"comparaison : {len(lignes)} affirmation(s), minimum {MIN_LIGNES}")
    for c in lignes:
        v = c[-1].lower()
        if len(c) != 4 or not all(c):
            m.append(f"comparaison : ligne incomplète « {' | '.join(c)[:80]} »")
        elif v in REFUSES:
            m.append(f"{c[-1]} à {c[0]} : {c[1][:80]}")
        elif v not in ACCEPTES:
            m.append(f"verdict inconnu « {c[-1]} » : {c[1][:60]}")
    return m

def git(*args, check=True):
    r = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=REPO,
                       capture_output=True, text=True)
    if check and r.returncode != 0:
        raise Refus(f"git {args[0]} : {(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout

def commits_non_pousses():
    """Refuse si un commit local, non poussé, touche autre chose que des épisodes."""
    fichiers = [x for x in git("log", "--name-only", "--format=", "origin/main..HEAD").splitlines() if x]
    etrangers = sorted({x for x in fichiers if not PERMIS.match(x)})
    if etrangers:
        raise Refus("Des commits non poussés toucheraient aussi : " + ", ".join(etrangers)
                    + ". Les faire approuver et pousser d'abord.")

def pousser():
    helper = ('!f(){ echo username=x-access-token; echo "password=$(cat \'' + TOKEN_FILE + '\')"; }; f')
    r = subprocess.run(["git", "-c", f"credential.helper={helper}", "push", "origin", "main"],
                       cwd=REPO, capture_output=True, text=True)
    if r.returncode != 0:
        raise Refus("push refusé, l'épisode est dans un commit local. Relancer la même commande. "
                    + r.stderr.strip()[-300:])

def sortir(d, meta, etat):
    meta["etat"] = etat
    ecrire(f"{d}/meta.json", meta)
    os.makedirs(TRAITES, exist_ok=True)
    cible = f"{TRAITES}/{meta['id']}"
    if os.path.exists(cible):
        cible += f"-{datetime.now():%Y%m%d%H%M%S}"
    shutil.move(d, cible)
    return cible

def cmd_publier(a):
    with verrou():
        d = dossier(a.id)
        meta = lire(f"{d}/meta.json")
        if a.titre:
            meta["titre"], meta["description"] = a.titre, f"{a.titre}."
        f = flux(meta["flux"])
        manques = controles(d, meta)
        if manques:
            raise Refus("Publication refusée :\n  - " + "\n  - ".join(manques))
        commits_non_pousses()
        rel = f"{f['audio_dir']}/{meta['id']}.mp3"
        eps = lire(f"{REPO}/{f['episodes']}", []) or []
        deja = any(e["id"] == meta["id"] for e in eps)
        if deja and meta["etat"] != "commit local":
            raise Refus("Déjà dans le flux.")
        generes = [f["episodes"]] + [x["output"] for x in flux_tous()]
        if not deja:
            sales = git("status", "--porcelain", "--", *generes, rel).strip()
            if sales:
                raise Refus("Fichiers du flux déjà modifiés, à démêler d'abord :\n" + sales)
        print(f"Épisode : {meta['titre']}  →  flux {meta['flux']}, {rel}")
        print(f"Comparaison : {len(lignes_comparaison(open(f'{d}/comparaison.md', encoding='utf-8').read()))} "
              f"affirmations, aucune inexacte.")
        if not a.confirme:
            print("Aperçu seulement, rien n'est écrit. Après le oui sur cet épisode, ajouter --confirme.")
            return
        if not deja:
            try:
                os.makedirs(f"{REPO}/{f['audio_dir']}", exist_ok=True)
                shutil.copy2(f"{d}/audio.mp3", f"{REPO}/{rel}")
                eps.append({"id": meta["id"], "title": meta["titre"], "file": rel,
                            "pubDate": maintenant(), "description": meta["description"]})
                ecrire(f"{REPO}/{f['episodes']}", eps)
                subprocess.run([sys.executable, "build_feed.py"], cwd=REPO, check=True)
                chemins = generes + [rel]
                git("add", "--", *chemins)
                git("commit", "-q", "-m", f"Épisode contrôlé ({meta['flux']}) : {meta['titre']}", "--", *chemins)
            except (Refus, OSError, subprocess.CalledProcessError) as ex:
                git("reset", "-q", "--", *generes, rel, check=False)
                git("checkout", "-q", "--", *generes, check=False)
                if os.path.exists(f"{REPO}/{rel}"):
                    os.remove(f"{REPO}/{rel}")
                raise Refus(f"Publication annulée, dépôt remis en état : {ex}")
            meta["etat"] = "commit local"
            ecrire(f"{d}/meta.json", meta)
        pousser()
        nom = lambda s: re.sub(r"[^\w\-]+", "-", s).strip("-")[:80]
        try:
            os.makedirs(ARCHIVE, exist_ok=True)
            shutil.copy2(f"{d}/audio.mp3", f"{ARCHIVE}/{nom(meta['flux'])}-{nom(meta['titre'])}.mp3")
        except OSError as ex:
            print(f"(archive Dropbox échouée : {ex})")
        journal("publie", meta, marque=f"sorti:{meta['id']}", commit=git("rev-parse", "HEAD").strip())
        sortir(d, meta, "publié")
        base = (lire(f"{REPO}/feed_config.json") or {}).get("base_url", "").rstrip("/")
        print(f"✅ Publié : {base}/{f['output']}")

def cmd_rejeter(a):
    with verrou():
        d = dossier(a.id)
        meta = lire(f"{d}/meta.json")
        if meta["etat"] == "commit local":
            raise Refus("Déjà dans un commit local : défaire le commit d'abord.")
        meta["raison_rejet"] = a.raison
        journal("rejete", meta, marque=f"sorti:{meta['id']}", raison=a.raison)
        print("Rejeté, gardé dans", sortir(d, meta, "rejeté"))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="cmd", required=True)
    r = s.add_parser("retenir"); r.set_defaults(fn=cmd_retenir)
    r.add_argument("--flux", required=True); r.add_argument("--notebook", required=True)
    r.add_argument("--artefact", required=True); r.add_argument("--titre", default="")
    r.add_argument("--source", action="append"); r.add_argument("--essai", action="store_true")
    s.add_parser("synchro").set_defaults(fn=cmd_synchro)
    l = s.add_parser("lister"); l.add_argument("--json", action="store_true"); l.set_defaults(fn=cmd_lister)
    t = s.add_parser("transcrire"); t.add_argument("id"); t.set_defaults(fn=cmd_transcrire)
    b = s.add_parser("publier"); b.add_argument("id"); b.add_argument("--titre")
    b.add_argument("--confirme", action="store_true"); b.set_defaults(fn=cmd_publier)
    j = s.add_parser("rejeter"); j.add_argument("id"); j.add_argument("--raison", required=True)
    j.set_defaults(fn=cmd_rejeter)
    a = p.parse_args()
    try:
        a.fn(a)
    except Refus as ex:
        print(f"⛔ {ex}", file=sys.stderr); sys.exit(5)

if __name__ == "__main__":
    main()
