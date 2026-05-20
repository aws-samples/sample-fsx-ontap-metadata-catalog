# Contributing Guidelines

Thank you for your interest in contributing to this AWS sample. This repository
demonstrates how to deploy a queryable file metadata catalog for Amazon FSx for
NetApp ONTAP using Amazon S3 Tables and Amazon Athena. It is sample code, not
an actively maintained product, and the contribution surface is intentionally
narrow.

## Reporting bugs and feature requests

Use the [GitHub Issues](../../issues) tracker to report bugs or request
enhancements. Before opening a new issue, please check existing open and closed
issues to avoid duplicates. When reporting a bug, please include:

* A reproducible test case or series of steps
* The version of the code being used (commit hash or release tag)
* Any modifications relevant to the bug
* The version of any AWS services or runtimes involved

## Contributing via pull requests

Contributions via pull requests are welcome. Before submitting, please:

1. Open an issue to discuss any non-trivial change first, so we can confirm it
   aligns with the goals of the sample.
2. Fork the repository and create a feature branch from `main`.
3. Keep changes focused. One logical change per pull request.
4. Run the existing unit tests (`cd cdk && pytest tests/unit/`) and confirm they
   still pass.
5. Submit the pull request and respond to review feedback.

## Finding contributions to work on

Looking at existing issues is a great way to find something to contribute on.
Issues labeled `good first issue` are a good place to start.

## Code of Conduct

This project has adopted the [Amazon Open Source Code of Conduct](https://aws.github.io/code-of-conduct).
For more information see the [Code of Conduct FAQ](https://aws.github.io/code-of-conduct-faq) or contact
opensource-codeofconduct@amazon.com with any additional questions or comments.

## Security issue notifications

If you discover a potential security issue in this project, please notify AWS
Security via the [vulnerability reporting page](https://aws.amazon.com/security/vulnerability-reporting/).
**Please do not create a public GitHub issue for security vulnerabilities.**

## Licensing

See the [LICENSE](LICENSE) file for the project's licensing. By contributing,
you agree that your contributions will be licensed under the same terms.
