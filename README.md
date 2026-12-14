# OppsVlog MCP Server — Single-file package

The complete Python application and web dashboard are in **MCP.py**. HTML, CSS, JavaScript, REST API, video rendering helpers, and MCP tools are embedded in that one file. Only deployment configuration and dependency files remain separate.

## Render settings
- Build: `pip install --no-cache-dir -r requirements.txt`
- Start: `python -m uvicorn MCP:app --host 0.0.0.0 --port $PORT --proxy-headers`
- Health check: `/health`
- Set `PUBLIC_BASE_URL` to this Render service's exact HTTPS URL.

## Deploy
1. Replace the old repository files with the files in this ZIP at the repository root.
2. Confirm Render Root Directory is blank or points to this repository root.
3. Use the build and start commands above.
4. Set `PUBLIC_BASE_URL` to your actual `https://....onrender.com` address.
5. Clear build cache and deploy.
6. Test `/health`, then `/`, and use `/mcp` as the MCP endpoint.

## MCP SDK compatibility
This package pins `mcp==1.30.0` and uses its v1 API: `transport_security` is passed to the `FastMCP` constructor and `mcp.streamable_http_app()` is called with no arguments. It does not access private `_mcp_server` internals.

## Scope and limitations
The video renderer exports a designed storyboard/title-card MP4; it does not generate original AI video footage, narration, or music. Job state is in memory and resets when Render restarts. Render local output storage may be ephemeral. Add durable storage and authentication before using this for private or paid workflows.

The source was syntax-checked and package contents verified. A live Render deployment cannot be verified from this local build, so deployment success is not guaranteed until the service starts and `/health` responds.
