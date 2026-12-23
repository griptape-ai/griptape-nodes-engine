- `GetParameterSourcesRequest` names the node and parameter each data wire into a node's input came
  from, following the wire back through group proxy parameters and, for a node running in a loop pass,
  out of the pass to what feeds the loop's body. Each source lists the proxies it came through, says
  when its value was set on a proxy with no wire into it, and names the placed node when the source is
  a pass's copy. A provenance capture hook can use it to record what fed a saved file.
