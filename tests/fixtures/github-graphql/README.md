# GitHub GraphQL schema fixture

Source: [octokit/graphql-schema at 35101cbbe5e9d8aaf38d8436a0d2db11c8e93c9e](https://github.com/octokit/graphql-schema/tree/35101cbbe5e9d8aaf38d8436a0d2db11c8e93c9e), file `schema.graphql` (GitHub's published introspection schema). The exact original bytes are stored with gzip compression to keep the test fixture small. The SHA-256 of the **uncompressed** file is:

```
50f341397d0141b476032a7d33f932a20f51cb65bdd3524e0f5b775a9d5b2bc7
```

License: MIT, GitHub copyright, see LICENSE.md from the same commit. To update intentionally, obtain the schema from a new pinned commit, record the source and SHA-256, compress the unmodified bytes, and run all schema tests. Tests only use the local fixture; no API authentication, network access or private Project data is needed.
