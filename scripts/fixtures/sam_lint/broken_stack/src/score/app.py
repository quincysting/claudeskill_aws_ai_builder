import boto3

comprehend = boto3.client("comprehend")


def lambda_handler(event, context):
    scores = comprehend.detect_sentiment(Text=event["text"], LanguageCode="en")["SentimentScore"]
    result = {"text": event["text"], "neutral_score": round(scores["Neutral"], 2)}
    result["valid"] = not result["neutral_score"] < 0.9
    return result
