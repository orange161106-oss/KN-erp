# Deploy KNL Consumable ERP on Vercel and Render

## Render backend

### Fix for the December startup log

The log shows `ModuleNotFoundError: No module named 'numpy'` after installing the incomplete `requirements.txt`. The dependency list now includes NumPy, pandas and bcrypt, matching `pyproject.toml`. The logged start command also used `--reload` and port 8000. In the existing Render service, change Settings → Start Command to `uvicorn app.main:app --host 0.0.0.0 --port $PORT`. Set Build Command to `pip install .` and root directory to `backend`. Set `PYTHON_VERSION` to `3.12.12` in Render if an existing environment setting overrides `.python-version`. Redeploy the latest commit. The Blueprint applies these commands when used to manage the service; an existing manually configured service may need its settings updated in the dashboard.

Create a Render Blueprint from this repository using `render.yaml`, or create a Python Web Service manually. The root directory is `backend`, the build command is `pip install .`, and the start command is `uvicorn app.main:app --host 0.0.0.0 --port $PORT`. Set the health check path to `/health`.

Set `DATABASE_URL` to the production PostgreSQL connection URL and `AUTH_SECRET_KEY` to a random secret of at least 32 bytes. The Blueprint can generate the signing secret. Keep these values in Render's environment settings. Use a PostgreSQL URL with TLS as required by your database provider. Set `CORS_ALLOWED_ORIGINS` to a JSON array containing the exact frontend origin, for example `["https://your-project.vercel.app"]`. Add a custom domain as another array entry if used. Redeploy after changing the setting.

Apply the database migrations against the intended database with `alembic upgrade head` from the `backend` directory before serving the new version. Use a Render pre-deploy command on a paid service or run the migration through an authorized operator environment. Review the target database and backup before migrating an existing ERP. Provision ERP accounts and permissions through the approved process.

## Vercel frontend

Import the repository and set the project root directory to `frontend`. The included `vercel.json` configures Vite, the `dist` output and client navigation. Set `VITE_API_BASE_URL` to the public Render service URL, for example `https://knl-consumable-api.onrender.com`, without `/api` at the end. Redeploy the frontend after changing this build variable. Use the actual Render URL shown in the dashboard.

## Connection checks

Open the Render service's `/health` URL. A healthy response requires a working database connection. Open the Vercel site and sign in with an ERP account. If the browser reports a CORS error, check the exact Vercel origin in Render's `CORS_ALLOWED_ORIGINS` and redeploy. Preview deployments have different origins and must be added explicitly when needed.

Render free web services spin down after inactivity and can take time to wake. A paid instance removes the free service's idle spin down. Check Render logs for startup, database or health check failures if the service remains unavailable. The configuration does not bypass hosting limits or guarantee continuous uptime.

Provider guidance is available in the [Render web service documentation](https://render.com/docs/web-services), [Render free service limitations](https://render.com/docs/free) and [Vercel Vite documentation](https://vercel.com/docs/frameworks/frontend/vite).
