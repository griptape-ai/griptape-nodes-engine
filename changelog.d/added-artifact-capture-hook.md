- Applications that embed the engine can record where each saved file came from by installing an
  artifact capture hook with `EventManager.set_artifact_capture_hook`. `WriteFileRequest` gains
  `provenance` (which node saved the file, and the project's capture and failure policies),
  `WriteFileResultSuccess` gains `provenance` (the record the hook wrote), and a failed record can
  fail a save with `provenance_write_failed`. The engine records nothing itself, and with no hook
  installed saves are unchanged.
