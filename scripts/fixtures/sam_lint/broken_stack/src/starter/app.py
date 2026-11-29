import json
import os

import boto3

sfn = boto3.client("stepfunctions")


def lambda_handler(event, context):
    body = event["Records"][0]["body"]
    sfn.start_execution(stateMachineArn=os.environ["SM_ARN"], input=body)
    return {"statusCode": 200, "body": json.dumps({"started": True})}
