- Nuke Script renders and baked copies report temporary job manifest and launcher startup
  errors. A clean exit counts as success only if the Nuke runner confirms it. Renders route
  these failures through **Failed**. **Save Baked Copy** also checks that the runner reports
  the requested destination and that a nonempty file exists there. It ignores surrounding
  whitespace in **Baked Script Output Path**.
  [#214](https://github.com/griptape-ai/griptape-nodes-library-nuke/issues/214)
