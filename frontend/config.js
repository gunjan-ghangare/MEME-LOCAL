/*
 * Meme Caption Generator -- frontend config.
 *
 * Paste your API Gateway invoke URL below, then upload this file to S3
 * alongside index.html. See config.example.js for details on where to find it.
 *
 * This file is served to the browser, so treat it as public. No secrets here.
 */

window.APP_CONFIG = {
  apiEndpoint: "https://REPLACE_ME.execute-api.us-east-1.amazonaws.com/prod/generate-caption"
};
