{
  lib,
  buildGoModule,
  fetchFromGitHub,
}:
buildGoModule rec {
  pname = "olla";
  version = "0.2.0";

  src = fetchFromGitHub {
    owner = "thushan";
    repo = "olla";
    # The commit the annotated v0.2.0 tag points at.
    rev = "5e91c8c664629334dcf9519971480825988ea094";
    hash = "sha256-qUGlN49u600NlgK7W9Nc1mdQZ7iOJ2hrJtbwxv2kpSM=";
  };

  vendorHash = "sha256-CCGFgLe+ybSJLfcdIWMxfblcqWHro4FW97Z0DaZCzc0=";

  subPackages = [ "." ];

  # least-connections weighs each endpoint's active requests by its
  # `priority` (otherwise used only by the priority balancer), so a larger
  # backend can take a proportionally larger share. Equal priorities, the
  # default, keep upstream's behaviour.
  patches = [ ./weighted-least-connections.patch ];

  # The web dashboard is a separate npm build whose output (gitignored) is
  # embedded with `go:embed all:dist`. Without that folder the Go build fails,
  # so ship a one-page placeholder instead; run with `dashboard.enabled: false`.
  #
  # Olla reads the model name from at most the first 8 MB of a request body
  # (a constant, not a setting). Clients that put `model` after `messages`
  # and inline images exceed that, and such a request is then sent to any
  # backend, whether it serves the model or not. Scan as far as the largest
  # body Olla accepts by default (server.request_limits.max_body_size).
  postPatch = ''
    mkdir -p internal/app/handlers/dashboard/dist
    echo '<!doctype html><title>Olla</title><p>Dashboard not built in this package.</p>' \
      > internal/app/handlers/dashboard/dist/index.html
    substituteInPlace internal/adapter/inspector/body_inspector.go \
      --replace-fail "modelScanSize = 8 * 1024 * 1024" "modelScanSize = 100 * 1024 * 1024"
  '';

  # Only the llamacpp, lm-studio and ollama platform profiles are compiled in;
  # the rest (lemonade, vllm, openai-compatible, ...) are YAML files Olla reads
  # from ./config/profiles, relative to the working directory (link
  # $out/share/olla/config there, as modules/nixos/olla.nix does).
  postInstall = ''
    mkdir -p $out/share/olla/config
    cp -r config/profiles $out/share/olla/config/
  '';

  # The same build stamps upstream's GoReleaser injects.
  ldflags = [
    "-s"
    "-w"
    "-X github.com/thushan/olla/internal/version.Version=v${version}"
    "-X github.com/thushan/olla/internal/version.Commit=${lib.substring 0 7 src.rev}"
    "-X github.com/thushan/olla/internal/version.User=nix"
  ];

  # The tests start local HTTP servers and compare against the shipped
  # config/ and profile files; the build itself is what this package checks.
  doCheck = false;

  meta = {
    description = "Proxy and load balancer for local LLM servers (Ollama, Lemonade, llama.cpp, vLLM, LM Studio, ...)";
    homepage = "https://github.com/thushan/olla";
    license = lib.licenses.asl20;
    mainProgram = "olla";
    platforms = lib.platforms.unix;
  };
}
