"""Run from the checkout with uv run --locked --extra local python examples/local.py."""

from pathlib import Path

from redaxa_recognizer import Recognizer, Settings

from redaxa import Redaxa


def main():
    policy = Path(__file__).with_name("policy.yaml")
    with Redaxa.local(Recognizer(Settings(model=None)), policy=policy) as client:
        text = "Write to customer@example.nl"
        print(client.guard(text, target="model.input").require())
        print(client.guard("BSN 123456782", target="tool.input").action)
        with client.session(
            tenant_id="example", session_id="demo", destinations={"crm"}
        ) as session:
            token = session.pseudonymize(text)
            assert session.restore(token, destination="crm") == text


if __name__ == "__main__":
    main()
