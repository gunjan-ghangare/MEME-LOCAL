/*
 * Meme Caption Generator -- frontend config template.
 *
 * SETUP
 *   1. Copy this file to config.js:
 *          cp config.example.js config.js
 *   2. Replace the apiEndpoint value below with your API Gateway invoke URL.
 *   3. Upload BOTH index.html and config.js to your S3 bucket.
 *
 * Where to find the URL:
 *   API Gateway console -> your API -> Stages -> prod -> "Invoke URL",
 *   then append the resource path. It ends up looking like:
 *
 *       https://abc123xyz.execute-api.us-east-1.amazonaws.com/prod/generate-caption
 *
 *   Or from the CLI:
 *       aws apigateway get-rest-apis --query "items[?name=='meme-caption-api'].id"
 *
 * NOTE: This value ships to the browser, so it is public by design. Do not put
 * anything secret in this file -- no API keys, no credentials. The endpoint
 * itself is unauthenticated (see the README's cost-guardrails section).
 */

window.APP_CONFIG = {
  // Full invoke URL, including the stage name and the /generate-caption path.
  apiEndpoint: "https://REPLACE_ME.execute-api.us-east-1.amazonaws.com/prod/generate-caption"
};
