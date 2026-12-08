<div align="center">

# DispatchOS: Voice-Driven Agentic Logistics Operations

### Speak. Resolve. Move on.

**A voice-first assistant for last-mile delivery exceptions.**

<table align="center">
  <tr>
    <td align="center" width="110"><img src="https://cdn.simpleicons.org/react/61DAFB" alt="React logo" width="40" height="40"><br><sub>React</sub></td>
    <td align="center" width="110"><img src="https://cdn.simpleicons.org/typescript/3178C6" alt="TypeScript logo" width="40" height="40"><br><sub>TypeScript</sub></td>
    <td align="center" width="110"><img src="https://cdn.simpleicons.org/vite/646CFF" alt="Vite logo" width="40" height="40"><br><sub>Vite</sub></td>
    <td align="center" width="110"><img src="https://cdn.simpleicons.org/python/3776AB" alt="Python logo" width="40" height="40"><br><sub>Python</sub></td>
    <td align="center" width="110"><img src="https://cdn.simpleicons.org/fastapi/009688" alt="FastAPI logo" width="40" height="40"><br><sub>FastAPI</sub></td>
  </tr>
  <tr>
    <td align="center" width="110"><img src="https://cdn.simpleicons.org/googlegemini/8E75B2" alt="Google Gemini logo" width="40" height="40"><br><sub>Gemini Live</sub></td>
    <td align="center" width="110"><img src="https://cdn.simpleicons.org/googlecloud/4285F4" alt="Google Cloud logo" width="40" height="40"><br><sub>Google ADK</sub></td>
    <td align="center" width="110"><img src="https://cdn.simpleicons.org/postgresql/4169E1" alt="PostgreSQL logo" width="40" height="40"><br><sub>PostgreSQL</sub></td>
    <td align="center" width="110"><img src="https://cdn.simpleicons.org/docker/2496ED" alt="Docker logo" width="40" height="40"><br><sub>Docker</sub></td>
    <td align="center" width="110"><img src="https://cdn.simpleicons.org/googlecloud/4285F4" alt="Google Cloud logo" width="40" height="40"><br><sub>Cloud Run</sub></td>
  </tr>
</table>

*Build with Google Gemini Hackathon | Problem Statement 02 | Individual prototype by Omkar Kailas Jadhav*

</div>

---

## The idea

Delivery executives often have to switch between screens or call dispatch when a delivery fails or a parcel is damaged. DispatchOS lets an executive describe the exception by voice and guides them through the follow-up.

The prototype focuses on two workflows:

- **Failed delivery:** verify the assigned shipment, find an available delivery slot, record the attempt, and reschedule after the executive confirms.
- **Parcel damage:** verify the shipment, prepare a damage incident, place the parcel on hold, and notify dispatch in the demo console after confirmation.

The voice experience is designed for **Marathi, Hindi, and Hinglish**. Gemini Live handles the conversation and requests workflow tools. The FastAPI backend checks assignment and shipment state, prepares the action, and writes changes only after confirmation.

This hackathon prototype uses seeded Pune shipment data and demo personas. It does not use real customer data or connect to a carrier or transport-management system. Gemini Live requests are billable to the configured Google Cloud project.

## How it works

```mermaid
flowchart LR
    A[React web app<br/>Microphone and transcript] --> B[Gemini Live + Google ADK<br/>Conversation and tool selection]
    B --> C[FastAPI workflow tools<br/>Assignment and state checks]
    C --> D{Executive confirms?}
    D -- No --> B
    D -- Yes --> E[(PostgreSQL<br/>Shipment, incident, audit)]
    E --> B
```

The model does not write to the database directly. The backend validates tool requests, reads the current shipment state, asks for confirmation, and commits the approved change with an audit record.

### Technology

| Layer | Technologies |
| --- | --- |
| Web interface | React, TypeScript, Vite |
| Voice agent | Gemini Live, Google Agent Development Kit (ADK), function tools |
| API and workflow | Python 3.12, FastAPI, Pydantic, SQLAlchemy |
| Data and migrations | PostgreSQL 16, Alembic |
| Local packaging | Docker, Docker Compose |
| Hosted demo | Google Cloud Run, Cloud SQL, Artifact Registry, Secret Manager |

The app runs on Cloud Run in `asia-south1`; the configured Gemini Live model location is `us-central1`.

## Run locally on Windows

### Prerequisites

- Docker Desktop with Docker Compose
- Google Cloud CLI and Application Default Credentials for the mounted credentials file
- A Google Cloud project with the required Gemini/Vertex AI access if you want to use live voice

### 1. Configure the ignored environment file

```powershell
Copy-Item .env.example .env
notepad .env
```

Set a random URL-safe password in both `POSTGRES_PASSWORD` and `DATABASE_URL`. For example, generate one in PowerShell:

```powershell
$bytes = New-Object byte[] 32
$rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
$rng.GetBytes($bytes)
$dbPassword = [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
$rng.Dispose()
$dbPassword
```

Paste the generated value into both lines. Also set `GOOGLE_ADC_FILE` to the host path of your Application Default Credentials file, commonly:

```text
C:/Users/<your-windows-user>/AppData/Roaming/gcloud/application_default_credentials.json
```

Authenticate Application Default Credentials on the host if needed:

```powershell
gcloud auth application-default login
```

For live voice, set `GOOGLE_CLOUD_PROJECT` to the project that should receive Gemini charges. The example config uses `us-central1` and `gemini-3.8-live`. Never put the contents of the credentials file in `.env` or commit the credentials file.

### 2. Start the app

```powershell
docker compose up --build
```

Open [http://localhost:8080](http://localhost:8080). The app and PostgreSQL ports are bound to loopback. Stop the stack with `Ctrl+C`; to stop and remove the containers while retaining the database volume, run `docker compose down`.

## Security and prototype boundaries

- `.env`, password files, credential files, validation tokens, and the `docs/` folder are excluded from Git, Docker build context, and Cloud Build source uploads.
- Demo access is not real user authentication. A visitor can select a seeded demo executive; use sample data only.
- Shipment assignment, status, and workflow rules are checked server-side. State changes require confirmation and are recorded in the demo audit history.
- Notifications are sample records in the application. No SMS, email, or carrier integration is connected.
- This is a hardened hackathon prototype, not a production logistics system. A real deployment needs identity-backed access, production monitoring, operational integrations, and a cost review.

## Database interruption behavior

- SQLAlchemy validates pooled connections on checkout, recycles older connections, and uses bounded connection/pool timeouts. Read-only operations and the idempotent confirmation operation retry brief disconnects with short exponential backoff.
- If Cloud SQL is still unavailable, the API returns `503 Service Unavailable` with `Retry-After`; the web client retries reads and idempotent requests only. It does not automatically replay action preparation.
- `/api/health` is a liveness check that stays independent of PostgreSQL. `/api/ready` checks the database and is used by the local Compose health check.
- Cloud SQL maintenance can still make the database unavailable for several minutes. During that window, reads and writes requiring PostgreSQL may fail; after the instance returns, pooled connections are recreated. This prototype does not provide database high availability or zero-downtime writes.

## Repository layout

```text
backend/       FastAPI app, workflow tools, database, migrations
frontend/      React and TypeScript web app
compose.yaml   Local PostgreSQL and application services
Dockerfile     Multi-stage frontend build and non-root API image
.env.example   Safe local configuration template
```

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.
