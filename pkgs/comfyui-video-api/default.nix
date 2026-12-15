{ writers }:

# OpenAI-style video generation API (POST /v1/videos, GET /v1/videos/{id},
# GET /v1/videos/{id}/content) in front of a ComfyUI server, so clients that
# speak that API (Open WebUI's video generation, LiteLLM) can render videos
# with ComfyUI workflows. Queues jobs itself and makes long videos as chains
# of segments, joined with ffmpeg (the caller puts ffmpeg on PATH). Standard
# library only. workflows/ holds ready-made Wan 2.2 templates (GGUF).
# Tests: comfyui_video_api.test.py (see its top for how to run it).
(writers.writePython3Bin "comfyui-video-api" {
  # E501: long strings and dict literals read better unwrapped
  flakeIgnore = [ "E501" ];
} (builtins.readFile ./comfyui_video_api.py)).overrideAttrs
  (old: {
    passthru = (old.passthru or { }) // {
      workflows = ./workflows;
    };
  })
