# Deployment guide: AgriVibe on AWS EC2

This guide is enough to redeploy the whole system from scratch. It produces:

- the frontend, the backend and FieldSat on **live** Copernicus and Open-Meteo data;
- **only the frontend public**;
- secrets only in `.env` on the server;
- traces in Langfuse under `environment=production`.

Time needed: about 30 minutes. Cost: a `t3.small` costs about USD 0.02 an hour (roughly USD 15 a month) plus
20 GB of disk. Tear it down after the viva (step 10).

## 0. Before you start

You need:
- the four sets of keys from the README (OpenAI, Pinecone, Copernicus, Langfuse);
- an AWS account;
- your fork's `main` branch, with every pull request merged.

**Cost control first. These are required:**
1. **OpenAI spending limit.** platform.openai.com → Settings → Limits → set a monthly budget, for example USD 10,
   and an email alert below it.
2. **AWS budget alert.** AWS console → Billing and Cost Management → Budgets → Create budget → "Monthly cost
   budget" → amount USD 10 → your email. AWS emails you at 85% and 100%.
3. **Teardown plan.** Put a reminder in your calendar for the day after the viva: step 10 of this guide.

## 1. Launch the instance

EC2 console → **Launch instance**:

| Setting | Value |
|---|---|
| Name | `agrivibe` |
| AMI | Ubuntu Server 24.04 LTS (64-bit x86) |
| Instance type | `t3.small` (2 GB RAM; the setup script adds 2 GB swap for the image builds) |
| Key pair | create one (`agrivibe-key`, .pem) and keep the file safe |
| Storage | 20 GB gp3 |

## 2. Security group: only the frontend is public

In **Network settings → Edit → Create security group** (`agrivibe-sg`), add exactly these inbound rules:

| Type | Port | Source | Why |
|---|---|---|---|
| HTTP | 80 | 0.0.0.0/0 | the frontend (the only public service) |
| SSH | 22 | **My IP** | your administration only |

Add no rule for 8000 (backend) or 8001 (FieldSat). They are not published by `compose.yaml` either, so they are
unreachable from outside even if a rule were added by mistake. If you use HTTPS (step 9), add HTTPS 443 from
0.0.0.0/0.

Launch. Optionally allocate an **Elastic IP** and associate it with the instance, so the URL survives a stop and
start.

## 3. Connect

```bash
chmod 400 agrivibe-key.pem
ssh -i agrivibe-key.pem ubuntu@<public-ip>
```

## 4. Install Docker and clone the fork

```bash
curl -fsSL https://raw.githubusercontent.com/<your-github-user>/agrivibes/main/deploy/ec2-setup.sh -o ec2-setup.sh
bash ec2-setup.sh https://github.com/<your-github-user>/agrivibes.git
exit                                   # log out and back in, so docker runs without sudo
ssh -i agrivibe-key.pem ubuntu@<public-ip>
```

## 5. Secrets: `.env` on the server only

```bash
cd ~/agrivibes
cp .env.example .env
nano .env          # fill in every key
chmod 600 .env     # readable by you only
```

Set these production values in `.env`:

```
FRONTEND_PORT=80
SPECIALIST_TIMEOUT_S=90
TOOL_CACHE_TTL_S=600
TOOL_RETRIES=1
ASK_FIRST=true
```

`.env` is in `.gitignore`, and the Dockerfiles copy only source code, so keys never reach the repository or an image.
Compose passes `.env` to the backend and FieldSat at run time (`env_file`). The frontend gets no keys.

## 6. Start the stack

```bash
docker compose up -d --build        # first build: about 5 to 10 minutes
docker compose ps                   # fieldsat, backend, frontend all "healthy"
docker compose logs backend | grep "FieldSat tools"
```

The last line should list `list_fields, get_satellite_analysis, get_weather_context`. The backend refuses to start
if FieldSat cannot be reached.

Check that input moderation works. This must print nothing:

```bash
docker compose logs backend | grep "moderation failed"
```

If it prints `Error code: 403`, the OpenAI key may not call the Moderations endpoint and the guardrail is not
running. In the OpenAI platform, give the key's permissions "All" (or allow moderations), then restart with
`docker compose up -d backend`.

Production settings already in place:

| Setting | Where |
|---|---|
| No auto-reload; one worker | backend and FieldSat Dockerfiles run plain `uvicorn ... --workers 1` |
| `LANGFUSE_ENVIRONMENT=production` | `compose.yaml` (default for the backend) |
| Frontend waits 180 s for an answer | `compose.yaml`: `AGRIVIBE_TIMEOUT: "180"` |
| Proxy timeout of at least 180 s | no proxy in the default setup; with HTTPS, `deploy/Caddyfile` sets 180 s |
| Restarts after a crash or a reboot | `restart: unless-stopped` on every service |
| FieldSat on live data | `compose.yaml` runs FieldSat without `--demo` |

## 7. Documents for FieldOracle

The Pinecone index lives in Pinecone, not on the server. If you already uploaded the three sample PDFs from your
laptop with the same `PINECONE_API_KEY` and `PINECONE_INDEX`, they are already there.

Otherwise, upload them from **inside the Compose network** (the backend is not public). A throwaway curl container
does it:

```bash
cd ~/agrivibes
for pair in paddy_cultivation_guide.pdf:cultivation_guide \
            fertiliser_subsidy_circular_2026.pdf:policy \
            minneriya_field_records_2026.pdf:farm_record; do
  file=${pair%%:*}; category=${pair##*:}
  docker run --rm --network agrivibes_default -v "$PWD/backend/samples:/samples:ro" curlimages/curl \
    -sS -F "file=@/samples/$file" -F "category=$category" http://backend:8000/documents; echo
done
```

Re-uploading the same PDF does not duplicate it: chunk IDs are stable.

## 8. Check it

1. Open `http://<public-ip>/` from your laptop and ask "Should I spray?":
   - The reply should be "Which field is this about?", with a "Needs one more detail" step.
   - Answer "Minneriya", then "Leaf blast".
2. In Langfuse → Traces, filter **Environment = production**. Each turn is one trace.
3. Confirm that the backend is not public. Both of these must fail (time out):

   ```bash
   curl -m 5 http://<public-ip>:8000/health
   curl -m 5 http://<public-ip>:8001/mcp
   ```

4. Run the manual scenarios and paste the table into `docs/evaluation.md`:

   ```bash
   cd ~/agrivibes
   docker compose exec -T -e LANGFUSE_PROJECT_ID=<your-project-id> backend python - --group live \
     < backend/scripts/manual_scenarios.py
   ```

5. Failure scenario, with FieldSat stopped:

   ```bash
   docker compose stop fieldsat
   docker compose exec -T backend python - --only fieldsat-stopped < backend/scripts/manual_scenarios.py
   docker compose start fieldsat
   ```

Submit `http://<public-ip>/` (or your domain) as the deployed frontend URL.

## 9. Optional: HTTPS on your own domain (stretch)

1. Point a DNS **A record** for your domain at the Elastic IP.
2. Open 443 in the security group.
3. Add `DOMAIN=agrivibe.yourdomain.com` to `.env`.
4. Run:

   ```bash
   docker compose -f compose.yaml -f compose.https.yaml up -d --build
   ```

Caddy gets a Let's Encrypt certificate by itself. The frontend's own port is then no longer published: only Caddy
(80, 443) is public. Its proxy timeouts are 180 s.

## Updating after a new merge

```bash
cd ~/agrivibes
git pull
docker compose up -d --build
```

## What happens when a service goes down

| Down | Effect | Recovery |
|---|---|---|
| FieldSat | Chat keeps working. Weather and Farm Context are listed in `missing`, the answer says so, and knowledge questions are unaffected. | `restart: unless-stopped` brings it back. Failed readings were never cached, so the next question asks again. |
| Backend | The frontend shows "No answer this time". | Restarts by itself. Conversations, paused Ask First questions, the cache and saved fields are in memory and are lost (documented limitation). |
| Frontend | The site is down; nothing else is affected. | Restarts by itself. |
| OpenAI or Pinecone | Agents fail and are reported in `missing`. Moderation fails open and is recorded as `moderation_unavailable`. | Nothing to do on the server. |

## Local failure testing (not on the server)

The slow and failing verification fields exist only in FieldSat's demo mode:

```bash
echo "SPECIALIST_TIMEOUT_S=8" >> .env
echo "KNOWLEDGE_TIMEOUT_S=90" >> .env
docker compose -f compose.yaml -f compose.demo.yaml up -d --build
docker compose exec -T backend python - --group demo < backend/scripts/manual_scenarios.py
```

## 10. Tear down after the viva

1. EC2 → Instances → `agrivibe` → **Terminate**. The disk is deleted with it.
2. EC2 → Elastic IPs → **Release** the address (an unattached Elastic IP is billed).
3. EC2 → Security groups → delete `agrivibe-sg`. Key pairs → delete `agrivibe-key`.
4. Revoke or rotate the keys used on the server: OpenAI, Pinecone, Copernicus client, Langfuse.
5. Check Billing a day later: no running resources.
