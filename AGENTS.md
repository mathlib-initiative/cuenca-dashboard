# Cuenca dashboard development

The dashboard is read-only. It reads the Cuenca observer API v1 with one dedicated token and never sends that token to the browser.
The observer belongs to the main Cuenca repository. Change the observer contract in both repositories together.
Keep the runtime on the Python standard library. Keep provider, fleet and production host names out of code, images and examples.
Never commit credentials, site configuration, release archives or .cloudflare/.local files. Never post external comments.
Run scripts/check (Python 3.11 or later) after changes. Build the image and run its health check after Dockerfile changes.
