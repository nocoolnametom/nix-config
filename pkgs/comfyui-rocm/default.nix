# ComfyUI for AMD GPUs through AMD's ROCm PyTorch wheels.
#
# nixpkgs' ROCm PyTorch takes hours to build, and its gfx1151 (Strix Halo)
# support trails AMD's own wheels, which bundle the ROCm runtime. So this is a
# pinned ComfyUI source plus an FHS environment in which a pip virtualenv of
# those wheels runs; the `comfyui-rocm` command makes or refreshes the venv
# (see the comfyui-rocm service) and starts ComfyUI from it.
{
  lib,
  buildFHSEnv,
  fetchFromGitHub,
  writeShellScript,
  python312,
}:
let
  version = "0.48.0";

  src = fetchFromGitHub {
    owner = "comfyanonymous";
    repo = "ComfyUI";
    rev = "6fe8a34635f29664a0e2b12cc135c4426fe24dda";
    hash = "sha256-5z+bmiPy/hqRvrYkWB6rootcMFzpXz5nnx++mNcK1P8=";
  };

  # GGUF model loaders (quantized Wan, Flux and others).
  ggufNodes = fetchFromGitHub {
    owner = "city96";
    repo = "ComfyUI-GGUF";
    rev = "6ea2651e7df66d7585f6ffee804b20e92fb38b8a";
    hash = "sha256-/ZwecgxTTMo9J1whdEJci8lEkOy/yP+UmjbpOAA3BvU=";
  };

  # Usage: comfyui-rocm <venv dir> <torch index url> [ComfyUI arguments...]
  # Builds the venv on first use, and again when the index or the pinned
  # requirements change; then runs ComfyUI from the store.
  run = writeShellScript "comfyui-rocm-run" ''
    set -euo pipefail
    venv=$1 index=$2
    shift 2
    stamp="$index ${src} ${ggufNodes}"
    if [ "$(cat "$venv/.nix-stamp" 2>/dev/null)" != "$stamp" ]; then
      echo "comfyui-rocm: preparing $venv"
      rm -rf "$venv"
      ${python312}/bin/python3 -m venv "$venv"
      "$venv/bin/pip" install --no-cache-dir --upgrade pip
      "$venv/bin/pip" install --no-cache-dir --index-url "$index" torch torchvision torchaudio
      "$venv/bin/pip" install --no-cache-dir \
        -r ${src}/requirements.txt -r ${ggufNodes}/requirements.txt
      echo "$stamp" > "$venv/.nix-stamp"
    fi
    # The virtualenv links to the Python it was made with. After an update that
    # Python still uses the previous glibc, which finds no libraries in this
    # environment, so point the virtualenv at the current one. Installed
    # packages stay.
    if [ "$(readlink "$venv/bin/python3")" != ${python312}/bin/python3 ]; then
      rm -f "$venv"/bin/python*
      ${python312}/bin/python3 -m venv --without-pip "$venv"
    fi
    exec "$venv/bin/python" ${src}/main.py "$@"
  '';
in
buildFHSEnv {
  pname = "comfyui-rocm";
  inherit version;

  # What the pip wheels expect of a Linux system (manylinux), and what the
  # bundled ROCm runtime opens.
  targetPkgs =
    pkgs: with pkgs; [
      python312
      stdenv.cc.cc.lib # libstdc++, libgcc_s, libatomic, libgomp
      zlib
      zstd
      bzip2
      xz
      libffi
      openssl
      expat
      numactl
      libdrm
      elfutils
      libGL
      glib
    ];

  runScript = run;

  passthru = {
    inherit src ggufNodes;
  };

  meta = {
    description = "ComfyUI for AMD GPUs, run from a virtualenv of AMD's ROCm PyTorch wheels";
    homepage = "https://github.com/comfyanonymous/ComfyUI";
    license = lib.licenses.gpl3Only;
    platforms = [ "x86_64-linux" ];
    mainProgram = "comfyui-rocm";
  };
}
