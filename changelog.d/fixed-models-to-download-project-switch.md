- Models listed in a project's `models_to_download` now download when that project becomes
  current, including at startup. Before, only the list in effect when the engine started was
  downloaded, so a project's own list could be skipped.
