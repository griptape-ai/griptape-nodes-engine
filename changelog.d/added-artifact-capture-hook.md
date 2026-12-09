- Applications that embed the engine can record where each saved file came from by installing an
  async artifact capture hook with `EventManager.set_artifact_capture_hook`; with none installed,
  saves are unchanged. A save whose required record can't be written fails with
  `provenance_write_failed` and the file is not saved; the producing node and situation ride
  `WriteFileRequest.provenance` and the record's details come back on
  `WriteFileResultSuccess.provenance`.
