{ writers, python3Packages }:

# Rebuilds manga pages as photorealistic comics: each panel Magiv3 found is
# described by a vision LLM (OpenAI-style chat API) and rendered on ComfyUI
# with Z-Image Turbo, guided by the panel's edges (ControlNet Union), then put
# back into its frame with the original speech balloons on top. Every panel
# first passes a minimal content gate (skips blank/text panels).
# Configuration is TOML (/etc/manga-photo/config.toml, then the user's, then
# --config files); see the top of manga_photo.py.
# Tests: manga_photo.test.py (see its top for how to run it).
writers.writePython3Bin "manga-photo" {
  libraries = [ python3Packages.pillow ];
  # E501: long prompt strings and workflow dicts read better unwrapped
  flakeIgnore = [ "E501" ];
} (builtins.readFile ./manga_photo.py)
