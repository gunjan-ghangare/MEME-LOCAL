# Meme Caption Generator 🍳

Upload a picture, get three AI-written meme captions. Amazon Bedrock (Nova Lite)
does the joke writing, Lambda does the plumbing, GitHub Pages or S3 serves the
page.

```
Browser  (GitHub Pages, HTTPS)
      │  POST { image: "<base64>" }
      ▼
API Gateway  ──►  Lambda  ──►  Bedrock: amazon.nova-lite-v1:0
   REST API      (Python)        Converse API, vision input
      │
      ◄── { "captions": ["...", "...", "..."] }
```

The frontend is a static page, so it can live on **GitHub Pages** (free, HTTPS,
deployed by GitHub Actions) or **S3** (the original brief). Both are documented;
Pages is the easier of the two.

**It works before you touch AWS.** With no backend configured, the page falls
back to an in-browser caption engine, so a fresh deploy is immediately usable.
Wire up Bedrock when you want real AI captions. See
[Two caption modes](#two-caption-modes).

## Two caption modes

| | Offline (default) | Live |
|---|---|---|
| Needs AWS | no | yes |
| Where captions come from | your browser | Amazon Bedrock, Nova Lite |
| How they are chosen | image analysed for brightness, saturation, detail and orientation, then matched against a tagged caption bank | a vision model actually looks at your image |
| Badge in the UI | `🔌 OFFLINE` | `✨ NOVA LITE` |
| Cost | nothing | fractions of a cent per image |

Offline mode is **not** a language model. It reads a few cheap visual signals
off a downscaled canvas and picks from 64 hand-written captions tagged by trait,
so a dark photo gets different lines than a bright one and Retry keeps shuffling.
The UI labels it plainly, because presenting template output as AI-generated
would be dishonest.

Live mode switches on by itself as soon as `apiEndpoint` in `config.js` is a real
URL. No flag to flip. And if a live call fails, the error is shown along with a
one-click **Use offline captions instead** link, so a misconfigured backend never
leaves the page as a dead end.

## Contents

| Path | What it is |
|---|---|
| `frontend/index.html` | The whole UI: HTML, CSS, and JS in one file |
| `frontend/config.js` | Where the API Gateway URL goes |
| `frontend/config.example.js` | Template + notes for the above |
| `frontend/.nojekyll` | Stops Jekyll touching the site on Pages |
| `backend/lambda_function.py` | Lambda handler, calls Bedrock |
| `backend/test_lambda_function.py` | 75 offline tests, Bedrock mocked |
| `backend/requirements-dev.txt` | Test-only dependencies |
| `backend/iam-policy.json` | `bedrock:InvokeModel` scoped to Nova Lite |
| `backend/trust-policy.json` | Lets Lambda assume its execution role |
| `backend/github-oidc-trust-policy.json` | Lets this repo assume the deploy role |
| `backend/github-deploy-policy.json` | Permissions for the deploy role |
| `.github/workflows/ci.yml` | Tests + static checks on every push and PR |
| `.github/workflows/deploy-frontend.yml` | Publishes `frontend/` to GitHub Pages |
| `.github/workflows/deploy-backend.yml` | Ships the handler to Lambda via OIDC |
| `.env.example` | Deployment variables for the CLI commands below |

## Deployment routes

| You want | Do this |
|---|---|
| Fastest working demo | Steps 1-4 (AWS backend), then [Step 5A](#step-5a--github-pages-recommended) |
| Everything on AWS | Steps 1-4, then [Step 5B](#step-5b--s3-static-hosting) |
| Push-to-deploy for both | The above, plus [CI/CD](#cicd-with-github-actions) |

## Before you start

You need an AWS account, plus either the console or AWS CLI v2 (`aws --version`).
Everything below shows the CLI path with the console equivalent noted, so use
whichever you prefer.

For the GitHub Pages route you also want a GitHub repo and, optionally, the
[`gh` CLI](https://cli.github.com/) (`gh --version`) — every `gh` command here
has a console equivalent.

If you are going the CLI route, set your variables up front:

```bash
cp .env.example .env
# edit .env -- at minimum change BUCKET_NAME to something globally unique
source .env
```

Pick a region where Nova Lite is available. `us-east-1` and `us-west-2` are the
safe choices; `eu-west-1`, `eu-central-1`, `ap-south-1`, `ap-northeast-1` and
several others also carry it. Verify for your region before you build:

```bash
aws bedrock list-foundation-models --region "$AWS_REGION" \
  --by-provider Amazon \
  --query "modelSummaries[?contains(modelId,'nova-lite')].modelId"
```

Empty result means wrong region. Check the
[supported models list](https://docs.aws.amazon.com/bedrock/latest/userguide/models-supported.html)
and pick another.

---

## Step 1 — Turn on Bedrock model access

Model access is **off by default**. Nothing else works until you do this, and it
is the single most common reason this app returns a 403.

**Console:**

1. Open the [Amazon Bedrock console](https://console.aws.amazon.com/bedrock/)
   and confirm the region selector matches your `AWS_REGION`.
2. In the left nav, scroll to the bottom: **Model access**.
3. Click **Modify model access** (or **Enable specific models**).
4. Tick **Nova Lite** under the Amazon group.
5. **Next → Submit.**
6. Wait until the status reads **Access granted**. Amazon models are usually
   instant; refresh if it sits on "In progress".

Confirm it took:

```bash
aws bedrock get-foundation-model \
  --model-identifier amazon.nova-lite-v1:0 \
  --region "$AWS_REGION" \
  --query "modelDetails.modelLifecycle.status"
```

> Model access is **per region**. Enabling it in `us-east-1` does nothing for
> `us-west-2`.

---

## Step 2 — Create the Lambda execution role

Two pieces: a trust policy (Lambda may assume the role) and a permissions policy
(the role may invoke Nova Lite, and nothing else).

```bash
# 2a. Create the role
aws iam create-role \
  --role-name "$LAMBDA_ROLE_NAME" \
  --assume-role-policy-document file://backend/trust-policy.json

# 2b. CloudWatch Logs, so you can debug
aws iam attach-role-policy \
  --role-name "$LAMBDA_ROLE_NAME" \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole

# 2c. Bedrock invoke, scoped to one model
#     NOTE: backend/iam-policy.json is written for us-east-1. If you are
#     deploying elsewhere, edit the region in the Resource ARN first.
aws iam put-role-policy \
  --role-name "$LAMBDA_ROLE_NAME" \
  --policy-name "$LAMBDA_POLICY_NAME" \
  --policy-document file://backend/iam-policy.json

# 2d. Save the ARN for the next step
export ROLE_ARN=$(aws iam get-role --role-name "$LAMBDA_ROLE_NAME" \
  --query "Role.Arn" --output text)
echo "$ROLE_ARN"
```

**Console:** IAM → Roles → Create role → AWS service → Lambda → attach
`AWSLambdaBasicExecutionRole` → create. Then open the role → Add permissions →
Create inline policy → JSON tab → paste `backend/iam-policy.json`.

The policy grants exactly one action on one resource:

```json
{
  "Effect": "Allow",
  "Action": "bedrock:InvokeModel",
  "Resource": ["arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-lite-v1:0"]
}
```

Foundation-model ARNs carry a region but no account ID, hence the `::`.

<details>
<summary>If you switch to a cross-region inference profile (<code>us.amazon.nova-lite-v1:0</code>)</summary>

A profile fans requests out across regions, so the policy needs the profile ARN
plus the underlying model ARN in **every** destination region:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "bedrock:InvokeModel",
      "Resource": [
        "arn:aws:bedrock:us-east-1:YOUR_ACCOUNT_ID:inference-profile/us.amazon.nova-lite-v1:0",
        "arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-lite-v1:0",
        "arn:aws:bedrock:us-east-2::foundation-model/amazon.nova-lite-v1:0",
        "arn:aws:bedrock:us-west-2::foundation-model/amazon.nova-lite-v1:0"
      ]
    }
  ]
}
```

Then set the Lambda's `BEDROCK_MODEL_ID` to `us.amazon.nova-lite-v1:0`. For a
weekend project the plain model ID is fine; profiles mainly buy you throughput
headroom.
</details>

IAM is eventually consistent. If the next step complains the role cannot be
assumed, wait ten seconds and retry.

---

## Step 3 — Deploy the Lambda function

```bash
cd backend
zip function.zip lambda_function.py
cd ..

aws lambda create-function \
  --function-name "$LAMBDA_NAME" \
  --runtime python3.13 \
  --role "$ROLE_ARN" \
  --handler lambda_function.lambda_handler \
  --zip-file fileb://backend/function.zip \
  --timeout 30 \
  --memory-size 512 \
  --region "$AWS_REGION" \
  --environment "Variables={BEDROCK_MODEL_ID=$BEDROCK_MODEL_ID,ALLOWED_ORIGIN=$ALLOWED_ORIGIN,TEMPERATURE=$TEMPERATURE,MAX_TOKENS=$MAX_TOKENS,MAX_IMAGE_BYTES=$MAX_IMAGE_BYTES}"

export LAMBDA_ARN=$(aws lambda get-function --function-name "$LAMBDA_NAME" \
  --region "$AWS_REGION" --query "Configuration.FunctionArn" --output text)
```

**Console:** Lambda → Create function → Author from scratch → runtime
**Python 3.13** → under Permissions choose **Use an existing role** and pick
`meme-caption-lambda-role`. Paste `lambda_function.py` into the editor and
**Deploy**. Then in **Configuration → General configuration** set timeout to
30s and memory to 512 MB, and add the environment variables under
**Configuration → Environment variables**.

Two settings that matter more than they look:

- **Timeout 30s.** The default is 3 seconds. Nova Lite typically answers in
  2 to 6 seconds, but a cold start plus a large image will blow past 3s and you
  will get mystery 502s.
- **Memory 512 MB.** Decoding a multi-MB base64 image at 128 MB is slow and can
  OOM. Memory also scales CPU on Lambda, so this reduces latency too.

### Environment variables

| Variable | Default | Notes |
|---|---|---|
| `BEDROCK_MODEL_ID` | `amazon.nova-lite-v1:0` | Model or inference profile ID |
| `BEDROCK_REGION` | the Lambda's region | Set only to call Bedrock cross-region |
| `ALLOWED_ORIGIN` | `*` | Narrow to your site origin in Step 5 |
| `MAX_IMAGE_BYTES` | `5242880` | 5 MiB decoded cap |
| `MAX_TOKENS` | `300` | Output cap; keep small (see below) |
| `TEMPERATURE` | `0.9` | Lower for tamer captions, higher for chaos |
| `LOG_LEVEL` | `INFO` | `DEBUG` for more detail |

`MAX_TOKENS` is set explicitly on purpose. Leave it unset and Bedrock reserves
the model's entire output budget against your tokens-per-minute quota on every
call, which throttles you long before your actual traffic justifies it.

### Smoke-test it

```bash
# 1x1 red PNG, enough to prove the wiring works end to end
printf '{"image":"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="}' > /tmp/test-payload.json

aws lambda invoke \
  --function-name "$LAMBDA_NAME" \
  --region "$AWS_REGION" \
  --cli-binary-format raw-in-base64-out \
  --payload file:///tmp/test-payload.json \
  /tmp/lambda-out.json

cat /tmp/lambda-out.json
```

A `200` with three captions means the whole backend works. A `403` with
`access_denied` means Step 1 did not take. Full error reference is in
[Troubleshooting](#troubleshooting).

---

## Step 4 — Set up API Gateway

We use a **REST API** with **Lambda proxy integration**, so API Gateway passes
the raw request through and returns whatever the function produces, headers
included.

```bash
# 4a. Create the API
export API_ID=$(aws apigateway create-rest-api \
  --name "$API_NAME" \
  --endpoint-configuration types=REGIONAL \
  --region "$AWS_REGION" \
  --query "id" --output text)

# 4b. Find the root resource
export ROOT_ID=$(aws apigateway get-resources --rest-api-id "$API_ID" \
  --region "$AWS_REGION" --query "items[?path=='/'].id" --output text)

# 4c. Add /generate-caption
export RESOURCE_ID=$(aws apigateway create-resource \
  --rest-api-id "$API_ID" \
  --parent-id "$ROOT_ID" \
  --path-part generate-caption \
  --region "$AWS_REGION" \
  --query "id" --output text)
```

Now wire POST and OPTIONS. Both go to the same function: the handler answers
preflight itself, which is fewer moving parts than a mock integration.

```bash
for METHOD in POST OPTIONS; do
  aws apigateway put-method \
    --rest-api-id "$API_ID" --resource-id "$RESOURCE_ID" \
    --http-method $METHOD --authorization-type NONE \
    --region "$AWS_REGION"

  # integration-http-method is always POST for Lambda, regardless of $METHOD
  aws apigateway put-integration \
    --rest-api-id "$API_ID" --resource-id "$RESOURCE_ID" \
    --http-method $METHOD \
    --type AWS_PROXY --integration-http-method POST \
    --uri "arn:aws:apigateway:${AWS_REGION}:lambda:path/2015-03-31/functions/${LAMBDA_ARN}/invocations" \
    --region "$AWS_REGION"
done
```

Let API Gateway call the function, then deploy:

```bash
# 4d. Resource-based permission (wildcard stage so redeploys keep working)
export ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)

aws lambda add-permission \
  --function-name "$LAMBDA_NAME" \
  --statement-id apigateway-invoke \
  --action lambda:InvokeFunction \
  --principal apigateway.amazonaws.com \
  --source-arn "arn:aws:execute-api:${AWS_REGION}:${ACCOUNT_ID}:${API_ID}/*/*/generate-caption" \
  --region "$AWS_REGION"

# 4e. Deploy to a stage
aws apigateway create-deployment \
  --rest-api-id "$API_ID" \
  --stage-name "$API_STAGE" \
  --region "$AWS_REGION"

# 4f. Your endpoint
export API_ENDPOINT="https://${API_ID}.execute-api.${AWS_REGION}.amazonaws.com/${API_STAGE}/generate-caption"
echo "$API_ENDPOINT"
```

**Console:** API Gateway → REST API (not HTTP API, not private) → Build → New
API. Actions → Create Resource, name `generate-caption`. Actions → Create
Method → POST → Integration type **Lambda Function**, tick **Use Lambda Proxy
integration**, pick your function. Then Actions → **Enable CORS**, accept the
defaults, and Actions → **Deploy API** → new stage `prod`.

> The console's **Enable CORS** button creates an OPTIONS method backed by a mock
> integration. That is fine and interchangeable with the proxy approach above.
> Just don't do both halfway: if preflight breaks later, check which one is
> actually wired up.

### Test through the API

```bash
curl -sS -X POST "$API_ENDPOINT" \
  -H "Content-Type: application/json" \
  -d @/tmp/test-payload.json | python3 -m json.tool
```

Expect `{"captions": ["...", "...", "..."]}`. Check the preflight too:

```bash
curl -sS -i -X OPTIONS "$API_ENDPOINT" \
  -H "Origin: http://localhost:8000" \
  -H "Access-Control-Request-Method: POST" | head -20
```

You want a `200` carrying `Access-Control-Allow-Origin`.

---

## Step 5 — Host the frontend

Pick one: [5A GitHub Pages](#step-5a--github-pages-recommended) or
[5B S3](#step-5b--s3-static-hosting).

Either way the app finds its endpoint the same way. `index.html` reads
`window.APP_CONFIG.apiEndpoint` from `config.js`, falling back to an
`API_ENDPOINT_FALLBACK` constant in its script block if that file is absent.

```js
window.APP_CONFIG = {
  apiEndpoint: "https://abc123xyz.execute-api.us-east-1.amazonaws.com/prod/generate-caption"
};
```

Test locally first:

```bash
printf 'window.APP_CONFIG = {\n  apiEndpoint: "%s"\n};\n' "$API_ENDPOINT" > frontend/config.js
cd frontend && python3 -m http.server 8000
# open http://localhost:8000
```

> This URL is public by design — it ships to every visitor's browser. Never put
> credentials in `config.js`.

---

## Step 5A — GitHub Pages (recommended)

Free, HTTPS by default, and GitHub Actions redeploys on every push. The workflow
in `.github/workflows/deploy-frontend.yml` does the work; you set two things.

### 1. Enable Pages

Repo → **Settings** → **Pages** → under **Source** choose **GitHub Actions**.

Do not pick "Deploy from a branch" — the workflow uploads an artifact, which the
branch-based option ignores.

At this point the site is already live and usable in offline mode. The next step
is only needed for real Bedrock captions.

### 2. Add the API endpoint as a repository variable

Repo → **Settings** → **Secrets and variables** → **Actions** → **Variables**
tab → **New repository variable**.

| Name | Value |
|---|---|
| `API_ENDPOINT` | `https://abc123xyz.execute-api.us-east-1.amazonaws.com/prod/generate-caption` |

The workflow writes `frontend/config.js` from this at build time, so the real
URL never has to be committed. A *variable* rather than a *secret* is the honest
choice: the value is visible in the shipped JavaScript regardless, and secrets
get masked in logs which makes debugging harder for no gain.

Or set it from the CLI:

```bash
gh variable set API_ENDPOINT --body "$API_ENDPOINT"
```

### 3. Deploy

Push to `main`, or trigger it by hand:

```bash
gh workflow run deploy-frontend.yml
gh run watch
```

Your site lands at:

```
https://<owner>.github.io/<repo>/
```

### 4. Fix CORS — the step everyone gets wrong

`ALLOWED_ORIGIN` must be the **origin**, which is scheme + host only. It does
*not* include the repository path, and never has a trailing slash:

| | |
|---|---|
| Site URL | `https://gunjan.github.io/meme-caption-generator/` |
| ✅ `ALLOWED_ORIGIN` | `https://gunjan.github.io` |
| ❌ Wrong | `https://gunjan.github.io/meme-caption-generator` |
| ❌ Wrong | `https://gunjan.github.io/` |

Browsers send only the origin in the `Origin` header, and the comparison is an
exact string match. Include the path and every request fails CORS.

```bash
export PAGES_ORIGIN="https://<owner>.github.io"

aws lambda update-function-configuration \
  --function-name "$LAMBDA_NAME" \
  --region "$AWS_REGION" \
  --environment "Variables={BEDROCK_MODEL_ID=$BEDROCK_MODEL_ID,ALLOWED_ORIGIN=$PAGES_ORIGIN,TEMPERATURE=$TEMPERATURE,MAX_TOKENS=$MAX_TOKENS,MAX_IMAGE_BYTES=$MAX_IMAGE_BYTES}"
```

`update-function-configuration` replaces the entire environment map, so pass
every variable you want to keep. The backend workflow has a
`workflow_dispatch` input that does this merge for you:

```bash
gh workflow run deploy-backend.yml -f allowed_origin="https://<owner>.github.io"
```

Using a custom domain instead? `ALLOWED_ORIGIN` becomes `https://yourdomain.com`.

> **Both ends must be HTTPS.** Pages is HTTPS-only, so an `http://` API endpoint
> gets blocked as mixed content. API Gateway is HTTPS already, so this only bites
> if you hand-edit the URL. `index.html` detects the mismatch and says so
> instead of failing silently, and the deploy workflow refuses a non-HTTPS
> `API_ENDPOINT`.

### What the workflow does

1. Writes `config.js` from the `API_ENDPOINT` variable, JSON-escaped so odd
   characters cannot break the file. Warns (not fails) if the variable is unset,
   so the site still deploys and runs in offline mode.
2. Rejects a non-HTTPS endpoint before publishing.
3. Drops `config.example.js`, which is documentation rather than site content.
4. Touches `.nojekyll`.
5. Uploads `frontend/` and deploys, then prints the exact `ALLOWED_ORIGIN` you
   need in the run summary.

---

## Step 5B — S3 static hosting

The original brief. Choose this if you want everything inside AWS.

```bash
# 1. Create the bucket
aws s3 mb "s3://$BUCKET_NAME" --region "$AWS_REGION"

# 2. Static website hosting
aws s3 website "s3://$BUCKET_NAME" --index-document index.html

# 3. Allow a public bucket policy (blocked by default on new buckets)
aws s3api put-public-access-block \
  --bucket "$BUCKET_NAME" \
  --public-access-block-configuration \
    "BlockPublicAcls=false,IgnorePublicAcls=false,BlockPublicPolicy=false,RestrictPublicBuckets=false"

# 4. Public read on objects only
cat > /tmp/bucket-policy.json <<POLICY
{
  "Version": "2012-10-17",
  "Statement": [{
    "Sid": "PublicReadGetObject",
    "Effect": "Allow",
    "Principal": "*",
    "Action": "s3:GetObject",
    "Resource": "arn:aws:s3:::${BUCKET_NAME}/*"
  }]
}
POLICY

aws s3api put-bucket-policy \
  --bucket "$BUCKET_NAME" \
  --policy file:///tmp/bucket-policy.json

# 5. Upload
aws s3 cp frontend/index.html "s3://$BUCKET_NAME/index.html" \
  --content-type "text/html; charset=utf-8" --cache-control "no-cache"
aws s3 cp frontend/config.js "s3://$BUCKET_NAME/config.js" \
  --content-type "application/javascript; charset=utf-8" --cache-control "no-cache"

# 6. Your site
echo "http://${BUCKET_NAME}.s3-website-${AWS_REGION}.amazonaws.com"
```

**Console:** S3 → Create bucket (uncheck **Block all public access** and confirm
the warning) → open the bucket → **Properties** → Static website hosting →
Enable, index document `index.html` → **Permissions** → Bucket policy → paste
the JSON from step 4 above. Then upload `index.html` and `config.js`.

Note the two different URL shapes. The website endpoint
(`bucket.s3-website-region.amazonaws.com`) is the one that serves `index.html`
at the root; the REST endpoint (`bucket.s3.region.amazonaws.com`) will download
the file instead of rendering it. Use the website endpoint.

> **S3 website endpoints are HTTP only.** Two consequences: the browser's async
> clipboard API is unavailable, so the Copy buttons fall back to
> `document.execCommand("copy")` (already handled in `index.html`); and the page
> is not encrypted in transit. For HTTPS, put CloudFront in front of the bucket,
> or just use GitHub Pages (Step 5A), which is HTTPS out of the box.

### Lock down CORS

With the site live, replace the `*` wildcard with your real origin:

```bash
export WEBSITE_URL="http://${BUCKET_NAME}.s3-website-${AWS_REGION}.amazonaws.com"

aws lambda update-function-configuration \
  --function-name "$LAMBDA_NAME" \
  --region "$AWS_REGION" \
  --environment "Variables={BEDROCK_MODEL_ID=$BEDROCK_MODEL_ID,ALLOWED_ORIGIN=$WEBSITE_URL,TEMPERATURE=$TEMPERATURE,MAX_TOKENS=$MAX_TOKENS,MAX_IMAGE_BYTES=$MAX_IMAGE_BYTES}"
```

No trailing slash — the `Origin` header never has one, and the string must match
exactly. `update-function-configuration` replaces the whole environment map, so
pass every variable you want to keep.

---

## CI/CD with GitHub Actions

Three workflows ship with the repo.

| Workflow | Trigger | Does |
|---|---|---|
| `ci.yml` | every push + PR | Tests on Python 3.12/3.13, JS syntax, JSON/YAML validation |
| `deploy-frontend.yml` | push to `frontend/**` | Publishes to GitHub Pages |
| `deploy-backend.yml` | push to `backend/lambda_function.py` | Tests, then updates Lambda, then live smoke test |

`ci.yml` needs no configuration and no AWS account — Bedrock is mocked
throughout. Run the same suite locally:

```bash
pip install -r backend/requirements-dev.txt
pytest backend/ -v
```

### Deploy the backend from GitHub Actions

`deploy-backend.yml` updates an **existing** function, so complete Steps 2-4
first. It authenticates with OIDC, meaning no long-lived AWS keys live in
GitHub. Setup is three commands plus two files.

**1. Register GitHub as an OIDC provider** (once per AWS account):

```bash
aws iam create-open-id-connect-provider \
  --url https://token.actions.githubusercontent.com \
  --client-id-list sts.amazonaws.com
```

Already exists? `aws iam list-open-id-connect-providers` will show it. Reuse it.

**2. Create the deploy role.** Edit
`backend/github-oidc-trust-policy.json` and replace `YOUR_ACCOUNT_ID`,
`YOUR_GITHUB_USER`, and `YOUR_REPO`. Do the same for `YOUR_ACCOUNT_ID` and the
region in `backend/github-deploy-policy.json`.

```bash
aws iam create-role \
  --role-name meme-caption-deploy \
  --assume-role-policy-document file://backend/github-oidc-trust-policy.json

aws iam put-role-policy \
  --role-name meme-caption-deploy \
  --policy-name lambda-update \
  --policy-document file://backend/github-deploy-policy.json
```

The trust policy pins the `sub` claim to one repo and one branch:

```
repo:YOUR_GITHUB_USER/YOUR_REPO:ref:refs/heads/main
```

That condition is what stops any other repository assuming the role. Do not
loosen it to `repo:YOUR_USER/*` unless you mean it. The permissions policy
grants six Lambda actions on one function ARN — no `iam:*`, no `lambda:*`.

**3. Add repository variables:**

| Name | Example |
|---|---|
| `AWS_DEPLOY_ROLE_ARN` | `arn:aws:iam::123456789012:role/meme-caption-deploy` |
| `AWS_REGION` | `us-east-1` |
| `LAMBDA_NAME` | `meme-caption-generator` |

```bash
gh variable set AWS_DEPLOY_ROLE_ARN --body "arn:aws:iam::<account>:role/meme-caption-deploy"
gh variable set AWS_REGION --body "us-east-1"
gh variable set LAMBDA_NAME --body "meme-caption-generator"
```

Then push a change to `backend/lambda_function.py`, or:

```bash
gh workflow run deploy-backend.yml
```

The workflow runs the tests, packages only `lambda_function.py` (tests never
reach production), publishes a version, waits for it to go active, then invokes
it with a real 1×1 PNG. That last step is a genuine Bedrock call, so it doubles
as a check that model access is enabled. Captions land in the run summary.

> The smoke test costs one Nova Lite invocation per deploy — a fraction of a
> cent. It is worth it: it catches a missing `bedrock:InvokeModel` permission at
> deploy time instead of when a user clicks the button.

---

## Redeploying

With the workflows set up, `git push` is the whole story. By hand:

```bash
# Backend
cd backend && zip -FS function.zip lambda_function.py && cd ..
aws lambda update-function-code \
  --function-name "$LAMBDA_NAME" --region "$AWS_REGION" \
  --zip-file fileb://backend/function.zip

# Frontend -> GitHub Pages
gh workflow run deploy-frontend.yml

# Frontend -> S3
aws s3 sync frontend/ "s3://$BUCKET_NAME/" \
  --exclude "config.example.js" --exclude ".nojekyll" --cache-control "no-cache"
```

API Gateway changes need a fresh deployment to go live:

```bash
aws apigateway create-deployment \
  --rest-api-id "$API_ID" --stage-name "$API_STAGE" --region "$AWS_REGION"
```

---

## Cost and free tier

Three of the four services sit inside the free tier at this scale:

| Service | Free tier | This app |
|---|---|---|
| Lambda | 1M requests + 400k GB-s/month, always free | Comfortably inside |
| API Gateway | 1M REST calls/month, first 12 months | Comfortably inside |
| S3 | 5 GB, 20k GET, 2k PUT/month, first 12 months | Two files, or skip entirely |
| GitHub Pages | free on public repos | Two files |
| GitHub Actions | 2,000 min/month on free plans, unlimited on public repos | Seconds per run |
| **Bedrock** | **no free tier** | **pay per token** |

Hosting on Pages instead of S3 takes AWS out of the frontend entirely, which
also means nothing to clean up there later.

**Bedrock is the only thing that costs money.** Nova Lite is the cheapest
multimodal option and a single caption request is a small fraction of a cent,
so casual use lands in pennies. But the endpoint is unauthenticated, and an
unauthenticated public endpoint that spends money on every call is worth putting
a fence around. Two cheap guardrails:

```bash
# Cap concurrency so a traffic spike cannot fan out
aws lambda put-function-concurrency \
  --function-name "$LAMBDA_NAME" \
  --reserved-concurrent-executions 5 \
  --region "$AWS_REGION"

# Throttle the stage
aws apigateway update-stage \
  --rest-api-id "$API_ID" --stage-name "$API_STAGE" --region "$AWS_REGION" \
  --patch-operations \
    op=replace,path=/throttle/rateLimit,value=5 \
    op=replace,path=/throttle/burstLimit,value=10
```

Also set an [AWS Budgets](https://console.aws.amazon.com/billing/home#/budgets)
alert at a few dollars. Current rates are on the
[Bedrock pricing page](https://aws.amazon.com/bedrock/pricing/) — check them
rather than trusting a number in a README.

---

## Troubleshooting

The API returns a JSON `error` code with every failure. Match it here.

| Code | HTTP | Cause and fix |
|---|---|---|
| `access_denied` | 403 | Model access not enabled (Step 1), wrong region, or the role lacks `bedrock:InvokeModel`. Most common failure by a wide margin. |
| `model_not_found` | 404 | Nova Lite is not in this region, or `BEDROCK_MODEL_ID` has a typo. Re-run the `list-foundation-models` check. |
| `throttled` | 429 | Bedrock TPM/RPM quota. Wait and retry; the client already uses adaptive retry. Confirm `MAX_TOKENS` is set. |
| `invalid_request` | 400 | Not a JPG/PNG, over 5 MB, or malformed base64. The message says which. |
| `invalid_image` | 400 | Bedrock rejected the image. Usually corrupt or a mislabelled file. |
| `no_captions` | 422 | Model returned nothing usable, or content filters fired. Retry, or try another image. |
| `model_timeout` | 504 | Bedrock was slow. Retry. |
| `bedrock_unavailable` | 503 | Transient service issue. Retry. |
| `internal_error` | 500 | Unexpected. Check CloudWatch Logs. |

Tail the logs:

```bash
aws logs tail "/aws/lambda/$LAMBDA_NAME" --follow --region "$AWS_REGION"
```

**CORS error in the browser console.** The request never reached your code, so
Lambda logs will be empty. Check in order: is `apiEndpoint` in `config.js` the
full URL including `/prod/generate-caption`; does OPTIONS return 200 (the curl
in Step 4); does `ALLOWED_ORIGIN` match your site origin character for character
with no trailing slash; did you redeploy the API stage after changing methods.

On GitHub Pages the usual culprit is the repo path in `ALLOWED_ORIGIN`. It must
be `https://owner.github.io`, not `https://owner.github.io/repo`. Confirm what
the browser is actually sending:

```bash
curl -sS -i -X OPTIONS "$API_ENDPOINT" \
  -H "Origin: https://<owner>.github.io" \
  -H "Access-Control-Request-Method: POST" | grep -i access-control
```

The returned `Access-Control-Allow-Origin` has to match the `Origin` you sent, or
be `*`.

### GitHub Pages specifics

**Site shows "Offline mode" and captions feel generic.** Working as intended:
the `API_ENDPOINT` repository variable is unset, so the in-browser engine is
running. To switch to real Bedrock captions, set the variable under Settings →
Secrets and variables → Actions → **Variables** (not Secrets), then re-run the
deploy workflow. Variables are not picked up by an already-completed run.

**Pages deploy fails with "Resource not accessible by integration" or the
`github-pages` environment is missing.** Settings → Pages → Source is still
"Deploy from a branch". Switch it to **GitHub Actions**.

**Site returns 404.** The first Pages deploy can take a couple of minutes to
propagate. Confirm the workflow's deploy job finished green and use the URL it
printed. For a project site the path is `https://owner.github.io/repo/` — the
trailing slash matters when the repo name would otherwise look like a file.

**Blocked mixed content in the console.** Your endpoint is `http://`. Pages is
HTTPS, so browsers refuse the request. Use the `https://` API Gateway URL. The
deploy workflow now fails fast on this rather than shipping a broken site.

**Old version still loading.** Pages sits behind a CDN. Hard-reload
(<kbd>Ctrl</kbd>/<kbd>Cmd</kbd> + <kbd>Shift</kbd> + <kbd>R</kbd>) and confirm
the deploy job actually ran — the workflow only triggers on changes under
`frontend/**`, so a README-only commit will not republish.

**Backend deploy fails: "Not authorized to perform sts:AssumeRoleWithWebIdentity".**
The trust policy's `sub` condition does not match the workflow. It is pinned to
`refs/heads/main`, so pushing from another branch will not authenticate. Check
the exact `sub` claim in the failing run's logs and confirm the owner/repo casing
matches.

**502 Bad Gateway from API Gateway.** The function errored or timed out before
returning a valid proxy response. Almost always the 3-second default timeout —
confirm it is 30. Logs will show the real error.

**`Unknown service: 'bedrock-runtime'` or an unrecognised `converse` operation.**
The runtime's bundled boto3 is too old. Python 3.12 and 3.13 ship versions new
enough for the Converse API; older runtimes may not. Check the version, then add
a layer if needed:

```bash
mkdir -p /tmp/layer/python
pip install boto3 botocore -t /tmp/layer/python --quiet
cd /tmp/layer && zip -qr boto3-layer.zip python && cd -

LAYER_ARN=$(aws lambda publish-layer-version \
  --layer-name boto3-current \
  --zip-file fileb:///tmp/layer/boto3-layer.zip \
  --compatible-runtimes python3.13 \
  --region "$AWS_REGION" \
  --query LayerVersionArn --output text)

aws lambda update-function-configuration \
  --function-name "$LAMBDA_NAME" --layers "$LAYER_ARN" --region "$AWS_REGION"
```

**Request Entity Too Large / 413.** Lambda's synchronous payload ceiling is 6 MB
and base64 inflates bytes by roughly a third, so a 5 MB file becomes ~6.7 MB on
the wire. `index.html` downscales anything over 1 MB to a max edge of 1568 px
before upload, which keeps payloads small. If you rip that out, drop
`MAX_IMAGE_BYTES` to about 4 MB.

**Captions are bland or too literal.** Raise `TEMPERATURE` toward 1.0, or edit
`SYSTEM_PROMPT` in `lambda_function.py`. The prompt is plain text near the top of
the file and is the highest-leverage thing to tune.

**Site shows the old version.** Browser cache. Hard-reload, or re-upload with
`--cache-control "no-cache"` as shown above.

---

## How the backend works

`lambda_function.py`, in order:

1. **Method routing.** Answers `OPTIONS` preflight directly and rejects anything
   other than `POST`. Reads both REST API and HTTP API event shapes.
2. **Body parsing.** Handles JSON strings, base64-encoded bodies, and raw dicts
   from console tests. Accepts `image`, `image_base64`, `imageBase64`, or
   `imageData`.
3. **Validation.** Strips any `data:` URL prefix, checks the encoded length
   before allocating, decodes with `validate=True`, then re-checks the real byte
   count.
4. **Format detection by magic bytes.** PNG and JPEG signatures, not the
   client-supplied MIME type or extension — a client can lie about both. Also
   normalises `jpg` to the `jpeg` spelling Converse expects.
5. **Bedrock call** via the Converse API with the image as raw bytes (boto3
   base64-encodes blobs itself, so pre-encoding would double-encode), explicit
   `maxTokens`, and adaptive retry.
6. **Caption extraction.** Prefers the JSON object the prompt asks for, then
   falls back through fenced JSON, embedded JSON, bare arrays, and numbered or
   bulleted lines. Deduplicates, then pads or trims to exactly three so the UI
   always has three cards.
7. **Error mapping.** Each botocore error code becomes a specific status and a
   stable machine-readable code. CORS headers are attached to every response
   including failures — omit them on the error path and the browser reports a
   CORS error instead of your actual message.

Model output goes into the DOM via `textContent`, never `innerHTML`, so a
caption cannot inject markup.

---

## Cleanup

Deleting these stops all charges. Irreversible, so check the bucket name first.

```bash
# S3 (skip if you hosted on GitHub Pages)
aws s3 rm "s3://$BUCKET_NAME" --recursive
aws s3 rb "s3://$BUCKET_NAME"

# API Gateway + Lambda
aws apigateway delete-rest-api --rest-api-id "$API_ID" --region "$AWS_REGION"
aws lambda delete-function --function-name "$LAMBDA_NAME" --region "$AWS_REGION"

# Lambda execution role
aws iam delete-role-policy --role-name "$LAMBDA_ROLE_NAME" --policy-name "$LAMBDA_POLICY_NAME"
aws iam detach-role-policy --role-name "$LAMBDA_ROLE_NAME" \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
aws iam delete-role --role-name "$LAMBDA_ROLE_NAME"

# GitHub Actions deploy role, if you created one
aws iam delete-role-policy --role-name meme-caption-deploy --policy-name lambda-update
aws iam delete-role --role-name meme-caption-deploy
```

To take the Pages site down: Settings → Pages → Source → **None**, or delete the
`github-pages` deployment environment. Leave the OIDC provider in place if other
repos use it — it costs nothing.

Turning off Bedrock model access is optional; it costs nothing on its own.
