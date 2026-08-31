#!/usr/bin/python

import os
import sys
import ghApiClient

REPO_NAME = os.environ.get("GITHUB_REPOSITORY", "YOUR_ORGANIZATION/YOUR_REPO")

def lastReleaseId(tag):
    content = ghApiClient.readUrl(f'repos/{REPO_NAME}/releases')
    for l in content:
        draft = l["draft"]
        draft_tag = l["tag_name"]
        if str(draft) == 'True' and tag == draft_tag:
            return l["id"]

def publishRelease(tag):
    id = lastReleaseId(tag)
    payload = "{\"tag_name\":\"" + tag + "\", "
    payload += "\"draft\":" + "false" + ", "
    payload += "\"target_commitish\":\"" + "master" + "\"}"
    content = ghApiClient.postUrl(f'repos/{REPO_NAME}/releases/' + str(id), payload)
    return content

# main
def main(tag):
    publishRelease (tag)

# here start main
main(sys.argv[1])
