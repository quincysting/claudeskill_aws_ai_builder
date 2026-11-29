import os

import boto3

sfn = boto3.client("stepfunctions")
SM_ARN = os.environ["SM_ARN"]


def lambda_handler(event, context):
    failures = []
    for record in event["Records"]:
        try:
            sfn.start_execution(stateMachineArn=SM_ARN, name=record["messageId"], input=record["body"])
        except sfn.exceptions.ExecutionAlreadyExists:
            pass
        except Exception:
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}
