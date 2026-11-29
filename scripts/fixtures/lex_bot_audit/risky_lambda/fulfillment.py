"""Synthetic fulfillment code with the patterns lex_bot_audit.py reports. Never imported or run."""
from boto3.dynamodb.conditions import Attr


def handler(event, table):
    print(event)
    rows = table.scan(FilterExpression=Attr("card").eq("x") and Attr("kind").eq("card"))
    print("rows", rows)
    return {"sessionState": event["sessionState"]}
