- `GetConnectedFileDestinationRequest`, `GetConnectedDirectoryDestinationRequest` and
  `GetConnectedFileSequenceDestinationRequest` now find a settings node placed outside a loop when
  asked from a node running in one of the loop's passes. They answered that nothing was connected.
