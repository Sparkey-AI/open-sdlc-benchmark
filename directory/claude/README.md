# Sparkey SDLC Benchmark

This plugin connects Claude to the open SDLC and AI coding agent benchmark by Sparkey AI. It adds two things:

- A read-only remote MCP server with the benchmark's figures, definitions and method. It needs no account or sign-in.
- The sdlc-benchmark skill, which tells Claude how to answer from those figures and how to cite them.

The benchmark covers public open-source repositories on GitHub and public datasets of coding-agent sessions. The plugin holds text and settings only. It runs no code on your machine and reads none of your files.

Try asking:

- How long do pull requests by coding agents take to merge, compared with pull requests by people?
- What is a typical rework rate for open-source Python repositories?
- Which metrics does the benchmark have, and how is each one defined?

More: [the benchmark](https://sparkey.ai/sdlc-benchmark/), [the source repository](https://github.com/Sparkey-AI/open-sdlc-benchmark), [privacy](https://sparkey.ai/privacy/) and [support](https://github.com/Sparkey-AI/open-sdlc-benchmark/issues).

The skill and this text are under the MIT licence. The benchmark's data is under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
