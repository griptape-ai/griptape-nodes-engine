- Updating a library or switching its ref in "Library Management" now restarts the library's
  worker, so its nodes run the new code. Before, the worker kept running the code it had loaded,
  and kept running on the engine `distributed_execution.library_engines` named when it started,
  until the libraries were refreshed or the engine restarted.
