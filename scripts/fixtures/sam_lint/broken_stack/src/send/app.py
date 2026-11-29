import os

import boto3

ses = boto3.client("ses")
sms = boto3.client("pinpoint-sms-voice-v2")
sender = os.environ.get("SENDER")
caller_id = os.environ.get("ORIG_NUMBER")


def lambda_handler(event, context):
    for person in event.get("recipients", []):
        if person["channel"] == "email":
            ses.send_email(Source=sender, Destination={"ToAddresses": [person["email"]]},
                           Message={"Subject": {"Data": "Notice"}, "Body": {"Text": {"Data": event["text"]}}})
        else:
            sms.send_text_message(DestinationPhoneNumber=person["phone"], OriginationIdentity=app_id,
                                  MessageBody=event["text"])
    return {"sent": len(event.get("recipients", []))}
