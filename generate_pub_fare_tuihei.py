"""
Générateur de publicité vidéo — Fare Tuihei (confection de couronnes et bouquets de fleurs)
=============================================================================================

Style : Chaleureux / artisanal — gros plans sur des mains qui tressent des fleurs
Format : Vertical 9:16 (Instagram / TikTok Reels)

PRÉREQUIS AVANT EXÉCUTION :
1. pip install -r requirements.txt --break-system-packages
2. export FAL_KEY="ta-clé-id:ta-clé-secrète"   (créer une clé sur https://fal.ai/dashboard/keys)
3. Nécessite un accès internet sortant (ne fonctionne pas dans cet environnement Claude,
   qui a le réseau désactivé — à exécuter en local, sur un serveur, ou via Claude Code/terminal
   avec accès internet).
4. `ffmpeg` doit être installé (`apt install ffmpeg` ou `brew install ffmpeg`).

Ce script génère N scènes (image fixe -> animation courte avec son), puis les assemble
en un seul fichier vidéo vertical avec ffmpeg. Les scènes (prompts) sont définies dans
`scenes.json`, éditable sans toucher au code.

Le script reprend automatiquement là où il s'est arrêté en cas d'échec ou d'interruption
(fichier `manifest.json` dans le dossier de sortie) : les images/clips déjà générés ne sont
pas régénérés, sauf si `--force` est utilisé.

Coût estimé : ~0.03-0.05$ par image (Flux) + ~0.10-0.30$ par clip vidéo Kling (par scène)
              => environ 0.5 à 1.3$ pour la publicité complète (4 scènes par défaut).

Utilisation :
    python3 generate_pub_fare_tuihei.py                     # génère avec scenes.json
    python3 generate_pub_fare_tuihei.py --dry-run            # affiche les prompts, sans appel API
    python3 generate_pub_fare_tuihei.py --force              # régénère tout depuis zéro
    python3 generate_pub_fare_tuihei.py --scenes autre.json --output-dir ma_pub
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time

# ---------------------------------------------------------------------------
# 0. ARGUMENTS CLI
# ---------------------------------------------------------------------------
def parse_args():
    parser = argparse.ArgumentParser(description="Génère une publicité vidéo Fare Tuihei via fal.ai")
    parser.add_argument("--scenes", default="scenes.json", help="Fichier JSON décrivant les scènes")
    parser.add_argument("--output-dir", default="fare_tuihei_pub", help="Dossier de sortie")
    parser.add_argument("--force", action="store_true", help="Régénère toutes les scènes, ignore le manifest")
    parser.add_argument("--retries", type=int, default=3, help="Nombre de tentatives par appel API")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Affiche les prompts et le coût estimé sans appeler l'API ni nécessiter FAL_KEY",
    )
    return parser.parse_args()


# ---------------------------------------------------------------------------
# 1. UTILITAIRES : reprise (manifest) + retries avec backoff
# ---------------------------------------------------------------------------
def load_manifest(path: str) -> dict:
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {}


def save_manifest(path: str, manifest: dict) -> None:
    with open(path, "w") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)


def call_with_retries(func, *args, max_retries=3, initial_delay=2, description="", **kwargs):
    for attempt in range(1, max_retries + 1):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            if attempt == max_retries:
                raise RuntimeError(f"Échec après {max_retries} tentatives ({description}) : {e}") from e
            delay = initial_delay * (2 ** (attempt - 1))
            print(f"   ⚠️  Tentative {attempt}/{max_retries} échouée ({description}) : {e}")
            print(f"      Nouvelle tentative dans {delay}s...")
            time.sleep(delay)


def on_queue_update(update):
    import fal_client
    if isinstance(update, fal_client.InProgress):
        for log in update.logs:
            print(f"   ⏳ {log['message']}")


# ---------------------------------------------------------------------------
# 2. VÉRIFICATIONS DE PRÉREQUIS
# ---------------------------------------------------------------------------
def check_prerequisites(dry_run: bool) -> None:
    if dry_run:
        return  # dry-run n'appelle ni ffmpeg ni l'API fal.ai

    if shutil.which("ffmpeg") is None:
        raise RuntimeError(
            "ffmpeg n'est pas installé ou introuvable dans le PATH. "
            "Installe-le avec `apt install ffmpeg` ou `brew install ffmpeg`."
        )

    try:
        import fal_client  # noqa: F401
        import requests  # noqa: F401
    except ImportError as e:
        raise RuntimeError(
            f"Dépendance manquante ({e.name}). Installe-les avec : "
            "pip install -r requirements.txt --break-system-packages"
        ) from e

    if not os.environ.get("FAL_KEY"):
        raise RuntimeError(
            "FAL_KEY n'est pas défini. Fais : export FAL_KEY='ta-clé-id:ta-clé-secrète'"
        )


def load_scenes(path: str) -> list:
    if not os.path.exists(path):
        raise RuntimeError(f"Fichier de scènes introuvable : {path}")
    with open(path) as f:
        scenes = json.load(f)
    for scene in scenes:
        for key in ("name", "image_prompt", "video_prompt"):
            if key not in scene:
                raise RuntimeError(f"Scène invalide, champ '{key}' manquant : {scene}")
    return scenes


# ---------------------------------------------------------------------------
# 3. GÉNÉRATION IMAGE (Flux) — base de chaque scène
# ---------------------------------------------------------------------------
def generate_image(prompt: str, output_path: str, retries: int) -> str:
    import fal_client
    import requests

    print(f"🎨 Génération image : {prompt[:60]}...")

    def _call():
        return fal_client.subscribe(
            "fal-ai/flux-2/pro",
            arguments={
                "prompt": prompt,
                "image_size": "portrait_16_9",  # base verticale, sera adaptée en 9:16 par Kling
                "num_images": 1,
            },
            with_logs=True,
            on_queue_update=on_queue_update,
        )

    result = call_with_retries(_call, max_retries=retries, description="génération image")
    image_url = result["images"][0]["url"]

    def _download():
        response = requests.get(image_url, timeout=60)
        response.raise_for_status()
        with open(output_path, "wb") as f:
            f.write(response.content)

    call_with_retries(_download, max_retries=retries, description="téléchargement image")
    print(f"   ✅ Image sauvegardée : {output_path}")
    return image_url


# ---------------------------------------------------------------------------
# 4. ANIMATION VIDÉO (Kling image-to-video, avec son) — 9:16
# ---------------------------------------------------------------------------
def generate_video(image_url: str, prompt: str, output_path: str, retries: int) -> None:
    import fal_client
    import requests

    print(f"🎬 Animation vidéo : {prompt[:60]}...")

    def _call():
        return fal_client.subscribe(
            "fal-ai/kling-video/v2.6/pro/image-to-video",
            arguments={
                "prompt": prompt,
                "image_url": image_url,
                "duration": "5",
                "aspect_ratio": "9:16",
                "sound": True,
            },
            with_logs=True,
            on_queue_update=on_queue_update,
        )

    result = call_with_retries(_call, max_retries=retries, description="génération vidéo")
    video_url = result["video"]["url"]

    def _download():
        response = requests.get(video_url, timeout=120)
        response.raise_for_status()
        with open(output_path, "wb") as f:
            f.write(response.content)

    call_with_retries(_download, max_retries=retries, description="téléchargement vidéo")
    print(f"   ✅ Clip sauvegardé : {output_path}")


# ---------------------------------------------------------------------------
# 5. ASSEMBLAGE FINAL (ffmpeg) — concatène les clips en une seule pub
# ---------------------------------------------------------------------------
def assemble_final_video(clip_paths: list, output_dir: str, output_path: str) -> None:
    print("🔗 Assemblage des clips avec ffmpeg...")

    missing = [p for p in clip_paths if not os.path.exists(p)]
    if missing:
        raise RuntimeError(f"Clips manquants pour l'assemblage : {missing}")

    list_file = os.path.join(output_dir, "concat_list.txt")
    with open(list_file, "w") as f:
        for path in clip_paths:
            f.write(f"file '{os.path.abspath(path)}'\n")

    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0",
                "-i", list_file, "-c", "copy", output_path,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"Échec de l'assemblage ffmpeg :\n{e.stderr}") from e

    print(f"🎉 Publicité finale assemblée : {output_path}")


# ---------------------------------------------------------------------------
# 6. EXÉCUTION COMPLÈTE
# ---------------------------------------------------------------------------
def main():
    args = parse_args()
    check_prerequisites(dry_run=args.dry_run)
    scenes = load_scenes(args.scenes)

    if args.dry_run:
        cost_low, cost_high = 0.03 + 0.10 * len(scenes), 0.05 + 0.30 * len(scenes)
        print(f"📋 {len(scenes)} scène(s) définie(s) dans {args.scenes} :\n")
        for scene in scenes:
            print(f"— {scene['name']}")
            print(f"    image : {scene['image_prompt']}")
            print(f"    vidéo : {scene['video_prompt']}\n")
        print(f"💰 Coût estimé : ~{cost_low:.2f}$ à {cost_high:.2f}$ pour la publicité complète.")
        print("(dry-run : aucun appel API effectué)")
        return

    os.makedirs(args.output_dir, exist_ok=True)
    manifest_path = os.path.join(args.output_dir, "manifest.json")
    manifest = {} if args.force else load_manifest(manifest_path)

    clip_paths = []
    for scene in scenes:
        name = scene["name"]
        image_path = os.path.join(args.output_dir, f"{name}.png")
        video_path = os.path.join(args.output_dir, f"{name}.mp4")
        state = manifest.get(name, {})

        if state.get("video_done") and os.path.exists(video_path):
            print(f"⏭️  Scène '{name}' déjà terminée, reprise (utilise --force pour régénérer).")
            clip_paths.append(video_path)
            continue

        if state.get("image_url") and os.path.exists(image_path):
            print(f"⏭️  Image de '{name}' déjà générée, réutilisation.")
            image_url = state["image_url"]
        else:
            image_url = generate_image(scene["image_prompt"], image_path, args.retries)
            state["image_url"] = image_url
            manifest[name] = state
            save_manifest(manifest_path, manifest)

        generate_video(image_url, scene["video_prompt"], video_path, args.retries)
        state["video_done"] = True
        manifest[name] = state
        save_manifest(manifest_path, manifest)

        clip_paths.append(video_path)
        time.sleep(1)  # petite pause de courtoisie entre les appels

    final_path = os.path.join(args.output_dir, "fare_tuihei_pub_finale.mp4")
    assemble_final_video(clip_paths, args.output_dir, final_path)

    print(f"\n✅ Terminé ! Ta publicité verticale (9:16, ~{len(scenes) * 5}s) est prête :")
    print(f"   {os.path.abspath(final_path)}")
    print("\n💡 Astuce : ajoute le logo/texte 'Fare Tuihei' et les coordonnées en post-prod")
    print("   (CapCut, Premiere, ou même un autre appel fal-ai/flux-kontext/pro pour un overlay).")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        print(f"\n❌ {e}", file=sys.stderr)
        sys.exit(1)
