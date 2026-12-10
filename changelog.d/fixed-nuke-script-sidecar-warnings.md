- **Breaking:** Nuke Script fails by default when a script has no annotated inputs or outputs; turn
  off `nuke.empty_sidecar_is_error` in Library Settings to keep running scripts for their side effects.
  The node keeps existing ports when annotations are invalid. Renders fail if no declared outputs
  are produced, and Status shows Nuke diagnostics on failure.
  [#215](https://github.com/griptape-ai/griptape-nodes-library-nuke/issues/215)
