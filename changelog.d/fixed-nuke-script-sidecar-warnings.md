- **Breaking:** Nuke Script fails by default when the script has no annotated inputs or outputs.
  To keep running a script for its side effects, turn off `nuke.empty_sidecar_is_error` in Library
  Settings. Nuke Script keeps existing ports when annotations are invalid and asks you to refresh
  if annotations change the ports or controls. A run fails when it produces none of its declared
  outputs, and a sequence is published only when the current run writes every requested frame.
  Status includes recent Nuke diagnostics on failure, and Logs reports when it omits lines.
  If Nuke Script cannot read or save a rendered file, Status names the output and the run
  follows **Failed** when connected.
  [#215](https://github.com/griptape-ai/griptape-nodes-library-nuke/issues/215)
