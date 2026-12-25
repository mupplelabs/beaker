# Hello World Custom Domain Plugin

Minimal declarative custom domain plugin example for BEAKER (`manifest.yaml`, `categories.yaml`, `prompt.txt`, `locales/*.json`).

## Try it locally

```bash
cp -r docs/examples/custom_plugins/hello_world data/custom_plugins/
.venv/bin/uvicorn app.main:app --reload
```

Then open:
- `http://127.0.0.1:8000/inventory?domain=hello_world`
- `http://127.0.0.1:8000/items/capture?domain=hello_world`
