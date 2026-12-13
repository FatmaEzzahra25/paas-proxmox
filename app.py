"""
Mini PaaS sur Proxmox : colle un repo GitHub, choisis l'environnement,
et une VM Ubuntu est creee par Terraform puis l'application y est deployee.

Python 3 seulement (aucune dependance).  Il faut : terraform, ssh, git (dans le PATH).

Lancer :   python app.py
Ouvrir :   http://127.0.0.1:8080

Etapes d'un deploiement :
  1. la VM est ajoutee dans tf/vms.auto.tfvars.json
  2. terraform apply  -> clone du template Ubuntu (VM 9000) + cloud-init (IP, cle SSH)
  3. attente que SSH reponde
  4. SSH : installation (node / python / nginx), git clone du repo, service systemd
  5. test HTTP, puis affichage de l'URL
Supprimer une VM = la retirer du fichier + terraform apply (destroy).
"""
import json
import os
import re
import shutil
import ssl
import subprocess
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
TF_DIR = BASE / "tf"
VMS_FILE = TF_DIR / "vms.auto.tfvars.json"
DB_FILE = BASE / "deployments.json"
SSH_KEY = Path(os.environ.get("PAAS_SSH_KEY", str(Path.home() / ".ssh" / "paas_key")))
HOST, PORT = "127.0.0.1", 8080

IP_PREFIX = "192.168.150."
IP_POOL = range(161, 200)      # 192.168.150.161 -> .199
VMID_START = 310

GITHUB_RE = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,28}[a-z0-9])?$")
TOKEN_RE = re.compile(r"^[^@\s]+@[^!\s]+![^=\s]+=[0-9a-fA-F-]{36}$")
ENVS = ("auto", "node", "react", "python", "static")

lock = threading.RLock()   # reentrant : load_db/save_db prennent aussi le verrou
logs = {}
state = {
    "busy": False,
    "token": os.environ.get("TF_VAR_api_token", ""),
    "password": os.environ.get("TF_VAR_vm_password", ""),
}


# ---------------------------------------------------------------- stockage
def load_db():
    with lock:
        if not DB_FILE.exists():
            return {}
        try:
            text = DB_FILE.read_text(encoding="utf-8")
            return json.loads(text) if text.strip() else {}
        except (ValueError, OSError):
            # fichier corrompu : on le garde en .bad et on repart d'une base vide
            try:
                shutil.copy(DB_FILE, DB_FILE.with_name(DB_FILE.name + ".bad"))
            except OSError:
                pass
            return {}


def save_db(db):
    with lock:
        tmp = DB_FILE.with_name(DB_FILE.name + ".tmp")
        tmp.write_text(json.dumps(db, indent=2), encoding="utf-8")
        for _ in range(20):          # Windows : remplacement atomique (peut etre bloque un instant)
            try:
                os.replace(tmp, DB_FILE)
                return
            except PermissionError:
                time.sleep(0.05)
        os.replace(tmp, DB_FILE)


def update(dep_id, **fields):
    with lock:
        db = load_db()
        if dep_id in db:
            db[dep_id].update(fields)
            save_db(db)


def log(dep_id, msg):
    with lock:
        logs[dep_id] = logs.get(dep_id, "") + msg


def write_tfvars(exclude=None):
    """Ecrit tf/vms.auto.tfvars.json a partir de la base (une entree = une VM)."""
    db = load_db()
    vms = {d["name"]: {"vm_id": d["vm_id"], "ip": d["ip"], "cores": d["cores"],
                       "memory": d["memory"], "disk": d["disk"]}
           for k, d in db.items() if k != exclude}
    TF_DIR.mkdir(exist_ok=True)
    VMS_FILE.write_text(json.dumps({"vms": vms}, indent=2), encoding="utf-8")


def allocate(db):
    used_ips = {d["ip"] for d in db.values()}
    used_ids = {d["vm_id"] for d in db.values()}
    ip = next((IP_PREFIX + str(i) for i in IP_POOL if IP_PREFIX + str(i) not in used_ips), None)
    vm_id = VMID_START
    while vm_id in used_ids:
        vm_id += 1
    return ip, vm_id


def slugify(text):
    s = re.sub(r"[^a-z0-9-]+", "-", text.lower()).strip("-")
    return s[:29].strip("-") or "app"


# ---------------------------------------------------------------- commandes
def run(dep_id, cmd, env=None, cwd=None):
    log(dep_id, f"\n$ {' '.join(str(c) for c in cmd)}\n")
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    for line in p.stdout:
        log(dep_id, line)
    return p.wait()


def ssh_base(ip):
    return [shutil.which("ssh") or "ssh", "-i", str(SSH_KEY),
            "-o", "StrictHostKeyChecking=no", "-o", f"UserKnownHostsFile={os.devnull}",
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", f"ubuntu@{ip}"]


def run_ssh(dep_id, ip, script):
    """Execute un script bash (sudo) sur la VM via SSH ; renvoie (code, lignes PAAS_RESULT)."""
    cmd = ssh_base(ip) + ["sudo bash -s"]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    p.stdin.write(script.encode("utf-8"))   # binaire : pas de \r\n sous Windows
    p.stdin.close()
    result = {}
    for raw in p.stdout:
        line = raw.decode("utf-8", errors="replace")
        log(dep_id, line)
        if line.startswith("PAAS_RESULT"):
            result = dict(kv.split("=", 1) for kv in line.split()[1:] if "=" in kv)
    return p.wait(), result


def wait_ssh(dep_id, ip, timeout=300):
    log(dep_id, f"\n[PaaS] attente de SSH sur {ip} (jusqu'a {timeout}s)...\n")
    end = time.time() + timeout
    while time.time() < end:
        r = subprocess.run(ssh_base(ip) + ["true"], capture_output=True)
        if r.returncode == 0:
            log(dep_id, "[PaaS] SSH repond.\n")
            return True
        time.sleep(5)
    return False


def wait_http(url, timeout=60):
    ctx = ssl._create_unverified_context()
    end = time.time() + timeout
    while time.time() < end:
        try:
            urllib.request.urlopen(url, timeout=5, context=ctx)
            return True
        except urllib.error.HTTPError as e:
            if e.code < 400:
                return True
            time.sleep(3)        # 403/404/5xx : le site ne sert rien d'utile pour l'instant
        except Exception:
            time.sleep(3)
    return False


# ---------------------------------------------------------------- script de deploiement (sur la VM)
DEPLOY_SCRIPT = r"""
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
REPO='__REPO__'
ENVNAME='__ENV__'

echo "[VM] attente de cloud-init..."
cloud-init status --wait >/dev/null 2>&1 || true

echo "[VM] apt update + git"
apt-get update -y
apt-get install -y git curl ca-certificates

rm -rf /opt/app
git clone --depth 1 -- "$REPO" /opt/app
cd /opt/app

# ---- detection de l'environnement
if [ "$ENVNAME" = "auto" ]; then
  if [ -f package.json ]; then
    if grep -Eq '"(react-scripts|vite|react)"' package.json; then ENVNAME=react; else ENVNAME=node; fi
  elif [ -f requirements.txt ] || [ -f app.py ] || [ -f main.py ] || [ -f manage.py ]; then ENVNAME=python
  else ENVNAME=static; fi
fi
echo "[VM] environnement : $ENVNAME"

add_swap() {
  if [ ! -f /swapfile ]; then
    fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile || true
  fi
}

install_node() {
  add_swap
  curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
  apt-get install -y nodejs
}

make_service() {  # $1 = commande, $2 = port
cat > /etc/systemd/system/app.service <<UNIT
[Unit]
Description=Application deployee par le PaaS
After=network.target

[Service]
WorkingDirectory=/opt/app
Environment=PORT=$2
Environment=HOST=0.0.0.0
ExecStart=$1
Restart=always

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --now app
  sleep 4
  if ! systemctl is-active --quiet app; then
    echo "ERREUR : le service app ne tourne pas. Journal :"
    journalctl -u app -n 40 --no-pager
    exit 1
  fi
}

serve_static() {  # $1 = dossier source
  if [ ! -f "$1/index.html" ]; then
    echo "ERREUR : pas de index.html dans $1 : ce repo n'est pas un site statique."
    echo "Contenu du repo :"; ls "$1"
    exit 1
  fi
  apt-get install -y nginx
  rm -rf /var/www/html/*
  cp -r "$1"/. /var/www/html/
  rm -rf /var/www/html/.git
  systemctl enable --now nginx
  systemctl restart nginx
}

case "$ENVNAME" in
  node)
    install_node
    npm install --no-audit --no-fund
    make_service "/usr/bin/npm start" 3000
    echo "PAAS_RESULT env=node port=3000"
    ;;
  react)
    install_node
    npm install --no-audit --no-fund
    npm run build
    if [ -d build ]; then SRC=build; elif [ -d dist ]; then SRC=dist
    else echo "ERREUR : ni build/ ni dist/ apres npm run build"; exit 1; fi
    serve_static "$SRC"
    echo "PAAS_RESULT env=react port=80"
    ;;
  python)
    apt-get install -y python3 python3-venv python3-pip
    python3 -m venv venv
    if [ -f requirements.txt ]; then venv/bin/pip install -r requirements.txt; fi
    ENTRY=""
    for f in app.py main.py run.py server.py; do
      if [ -f "$f" ]; then ENTRY="$f"; break; fi
    done
    if [ -f manage.py ]; then
      CMD="/opt/app/venv/bin/python manage.py runserver 0.0.0.0:5000"
    elif [ -n "$ENTRY" ] && grep -q "Flask(" "$ENTRY"; then
      venv/bin/python -c "import flask" 2>/dev/null || venv/bin/pip install flask
      CMD="/opt/app/venv/bin/python -m flask --app ${ENTRY%.py} run --host 0.0.0.0 --port 5000"
    elif [ -n "$ENTRY" ]; then
      CMD="/opt/app/venv/bin/python $ENTRY"
    else
      echo "ERREUR : aucun fichier principal (app.py, main.py, run.py, server.py, manage.py)"
      exit 1
    fi
    make_service "$CMD" 5000
    echo "PAAS_RESULT env=python port=5000"
    ;;
  static)
    serve_static /opt/app
    echo "PAAS_RESULT env=static port=80"
    ;;
  *)
    echo "ERREUR : environnement inconnu"; exit 1 ;;
esac
echo "[VM] deploiement termine"
"""


def build_script(repo, env):
    return DEPLOY_SCRIPT.replace("__REPO__", repo).replace("__ENV__", env)


# ---------------------------------------------------------------- Terraform
def terraform_apply(dep_id, exclude=None):
    exe = shutil.which("terraform")
    if not exe:
        raise RuntimeError("terraform est introuvable dans le PATH")
    write_tfvars(exclude)
    env = dict(os.environ, TF_VAR_api_token=state["token"],
               TF_VAR_vm_password=state["password"], TF_IN_AUTOMATION="1")
    if not (TF_DIR / ".terraform").exists():
        if run(dep_id, [exe, "init", "-input=false", "-no-color"], env, TF_DIR) != 0:
            raise RuntimeError("terraform init a echoue")
    if run(dep_id, [exe, "apply", "-auto-approve", "-input=false", "-no-color"], env, TF_DIR) != 0:
        raise RuntimeError("terraform apply a echoue")


# ---------------------------------------------------------------- travaux
def deploy_job(dep_id):
    try:
        dep = load_db()[dep_id]
        update(dep_id, status="creation VM")
        terraform_apply(dep_id)

        update(dep_id, status="attente SSH")
        if not wait_ssh(dep_id, dep["ip"]):
            raise RuntimeError("SSH ne repond pas (VM demarree ? cle ~/.ssh/paas_key ?)")

        update(dep_id, status="installation")
        code, result = run_ssh(dep_id, dep["ip"], build_script(dep["repo"], dep["env"]))
        if code != 0:
            raise RuntimeError("le script de deploiement a echoue (voir le log)")

        port = int(result.get("port", 80))
        url = f"http://{dep['ip']}" + ("" if port == 80 else f":{port}")
        update(dep_id, status="verification", env_used=result.get("env", dep["env"]))
        log(dep_id, f"\n[PaaS] test HTTP sur {url} ...\n")
        if not wait_http(url):
            run_ssh(dep_id, dep["ip"], "journalctl -u app -n 30 --no-pager 2>&1 || true")
            raise RuntimeError(f"{url} ne renvoie pas de page valide (200-399) : pas de page "
                               "d'accueil, ou l'app n'ecoute pas sur 0.0.0.0 et le port indique")
        update(dep_id, status="en ligne", url=url)
        log(dep_id, f"\n>>> TERMINE : {url}\n")
    except Exception as e:
        update(dep_id, status="echec")
        log(dep_id, f"\n>>> ECHEC : {e}\n")
    finally:
        with lock:
            state["busy"] = False


def delete_job(dep_id):
    try:
        update(dep_id, status="suppression")
        log(dep_id, "\n[PaaS] suppression de la VM (terraform apply sans cette VM)...\n")
        terraform_apply(dep_id, exclude=dep_id)
        with lock:
            db = load_db()
            db.pop(dep_id, None)
            save_db(db)
        log(dep_id, "\n>>> VM supprimee\n")
    except Exception as e:
        update(dep_id, status="echec suppression")
        log(dep_id, f"\n>>> ECHEC suppression : {e}\n")
    finally:
        with lock:
            state["busy"] = False


def start_job(target, dep_id):
    with lock:
        if state["busy"]:
            return False
        state["busy"] = True
    threading.Thread(target=target, args=(dep_id,), daemon=True).start()
    return True


def github_runs(repo_url):
    m = GITHUB_RE.match(repo_url)
    if not m:
        return {"error": "URL invalide"}
    api = f"https://api.github.com/repos/{m.group(1)}/{m.group(2)}/actions/runs?per_page=5"
    req = urllib.request.Request(api, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": "mini-paas"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.load(r)
        return {"runs": [{"name": x["name"], "status": x["status"], "conclusion": x["conclusion"],
                          "branch": x["head_branch"], "date": x["created_at"], "url": x["html_url"]}
                         for x in data.get("workflow_runs", [])]}
    except Exception as e:
        return {"error": f"API GitHub : {e}"}


# ---------------------------------------------------------------- serveur HTTP
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
        if path in ("/", "/index.html"):
            data = (BASE / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif path == "/api/deployments":
            with lock:
                self.send_json({"busy": state["busy"], "has_token": bool(state["token"]),
                                "has_password": bool(state["password"]),
                                "deployments": load_db()})
        elif path == "/api/log":
            with lock:
                self.send_json({"log": logs.get(params.get("id", ""), "")})
        elif path == "/api/actions":
            dep = load_db().get(params.get("id", ""))
            if not dep:
                return self.send_json({"error": "deploiement inconnu"}, 404)
            self.send_json(github_runs(dep["repo"]))
        else:
            self.send_error(404)

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            d = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self.send_json({"error": "JSON invalide"}, 400)

        if self.path == "/api/deploy":
            repo = str(d.get("repo", "")).strip()
            m = GITHUB_RE.match(repo)
            if not m:
                return self.send_json(
                    {"error": "URL invalide. Format : https://github.com/utilisateur/projet"}, 400)
            env = str(d.get("env", "auto"))
            if env not in ENVS:
                return self.send_json({"error": "Environnement inconnu"}, 400)
            name = str(d.get("name", "")).strip().lower() or slugify(m.group(2))
            if not NAME_RE.match(name):
                return self.send_json(
                    {"error": "Nom invalide (minuscules, chiffres, tirets ; 30 car. max)"}, 400)
            try:
                cores = int(d.get("cores", 1))
                memory = int(d.get("memory", 1024))
                disk = int(d.get("disk", 8))
                assert 1 <= cores <= 4 and 512 <= memory <= 4096 and 4 <= disk <= 20
            except Exception:
                return self.send_json({"error": "Taille de VM invalide"}, 400)
            token = str(d.get("token", "")).strip() or state["token"]
            password = str(d.get("password", "")) or state["password"]
            if not TOKEN_RE.match(token):
                return self.send_json(
                    {"error": "Token Proxmox invalide (USER@REALM!TOKENID=UUID)"}, 400)
            if len(password) < 8:
                return self.send_json({"error": "Mot de passe VM : 8 caracteres minimum"}, 400)
            if not SSH_KEY.with_name(SSH_KEY.name + ".pub").exists():
                return self.send_json({"error": f"Cle SSH introuvable : {SSH_KEY}.pub"}, 400)
            with lock:
                if state["busy"]:
                    return self.send_json({"error": "Un deploiement est deja en cours"}, 409)
                db = load_db()
                if any(x["name"] == name for x in db.values()):
                    return self.send_json({"error": f"Le nom '{name}' existe deja"}, 400)
                ip, vm_id = allocate(db)
                if ip is None:
                    return self.send_json({"error": "Plus d'adresse IP libre"}, 409)
                state["token"], state["password"] = token, password
                dep_id = uuid.uuid4().hex[:8]
                db[dep_id] = {"name": name, "repo": f"https://github.com/{m.group(1)}/{m.group(2)}",
                              "env": env, "env_used": env, "vm_id": vm_id, "ip": ip,
                              "cores": cores, "memory": memory, "disk": disk,
                              "status": "en attente", "url": "",
                              "created": time.strftime("%Y-%m-%d %H:%M:%S")}
                save_db(db)
                logs[dep_id] = ""
            start_job(deploy_job, dep_id)
            return self.send_json({"ok": True, "id": dep_id})

        if self.path == "/api/delete":
            dep_id = str(d.get("id", ""))
            if dep_id not in load_db():
                return self.send_json({"error": "deploiement inconnu"}, 404)
            if not state["token"]:
                return self.send_json({"error": "Token Proxmox inconnu : cree d'abord une VM"}, 400)
            if not start_job(delete_job, dep_id):
                return self.send_json({"error": "Un travail est deja en cours"}, 409)
            return self.send_json({"ok": True})

        self.send_error(404)


if __name__ == "__main__":
    TF_DIR.mkdir(exist_ok=True)
    print(f"Mini PaaS (Proxmox) : http://{HOST}:{PORT}  (Ctrl+C pour arreter)")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
