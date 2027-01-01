# llama.cpp with NVIDIA's Dory 2.0 support, from a draft pull request
# (ggml-org/llama.cpp#32766, on top of #32765), for AMD GPUs through ROCm.
#
# An experiment, to run beside the normal llama.cpp and never instead of it.
# Drop this package once a release that llama-cpp-rocm follows has Dory 2.0.
{
  lib,
  fetchFromGitHub,
  llama-cpp-rocm,
}:
let
  rev = "98738892f86939ae07284cf42bee617f5e3fa748";
  flag = name: value: "-D${name}:STRING=${value}";
  replaced = [
    "-DLLAMA_BUILD_NUMBER:STRING="
    "-DLLAMA_BUILD_COMMIT:STRING="
  ];
in
llama-cpp-rocm.overrideAttrs (old: {
  pname = "llama-cpp-dory2";
  version = "0-unstable-2026-12-28";
  __intentionallyOverridingVersion = true;
  src = fetchFromGitHub {
    owner = "shan18";
    repo = "llama.cpp";
    inherit rev;
    hash = "sha256-+WFCY121lsgYdjEdtQD7k8b8tqbaFa3Hga+Y8TFDoec=";
  };
  # The pull request lets only CPU, CUDA and Metal run the new operation on the
  # GPU. ROCm builds the same source as CUDA; a tester reports it works.
  postPatch = (old.postPatch or "") + ''
    substituteInPlace ggml/src/ggml-backend.cpp --replace-fail \
      'strcmp(name, "CUDA") != 0 && strcmp(name, "MTL") != 0' \
      'strcmp(name, "CUDA") != 0 && strcmp(name, "ROCm") != 0 && strcmp(name, "MTL") != 0'
  '';
  cmakeFlags = lib.filter (f: !lib.any (p: lib.hasPrefix p f) replaced) old.cmakeFlags ++ [
    (flag "LLAMA_BUILD_NUMBER" "0")
    (flag "LLAMA_BUILD_COMMIT" (lib.substring 0 7 rev))
  ];
})
