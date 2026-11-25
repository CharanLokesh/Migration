# Deploy the console in Mumbai

These resources are already in account `263953132122`, region **Asia Pacific (Mumbai)** (`ap-south-1`): table `migrate`, role `migrate-lambda`, function `migrate`, and its function URL. Use the steps below only to rebuild them. Creating them again with the same names will fail because they exist.

CloudShell cannot be used until AWS finishes verifying this account. The steps use the console.

The steps create only what the app needs:

- one DynamoDB table
- one Lambda function
- one function URL

No EC2 instance, no VPC, and no client landing zone. The client network is created later from the website, in the client account.

## 1. Zip the code

On your PC, in PowerShell:

```powershell
cd C:\Users\heman\OneDrive\Desktop\Migration\src
Compress-Archive -Path app, agent -DestinationPath ..\migrate-lambda.zip -Force
```

The zip must contain the `app` folder at the top, not a folder named `src`.

## 2. Create the table

1. Open the [DynamoDB console](https://ap-south-1.console.aws.amazon.com/dynamodbv2/home?region=ap-south-1#create-table) with the region set to **Asia Pacific (Mumbai)**.
2. Choose **Create table**.
3. Table name: `migrate`
4. Partition key: `pk`, type String
5. Sort key: `sk`, type String
6. Table settings: **Customize settings**, capacity mode **Provisioned**.
7. Read capacity `5`, write capacity `5`.
8. Create the table and wait until it is **Active**.

## 3. Create the Lambda role

1. Open [IAM roles](https://console.aws.amazon.com/iam/home#/roles) and choose **Create role**.
2. Trusted entity: **AWS service**, use case **Lambda**.
3. Skip the managed-policy page, then name the role `migrate-lambda` and create it.
4. Open the role, **Add permissions**, **Create inline policy**, JSON:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:UpdateItem",
        "dynamodb:DeleteItem",
        "dynamodb:Query",
        "dynamodb:Scan",
        "dynamodb:BatchGetItem",
        "dynamodb:BatchWriteItem",
        "dynamodb:DescribeTable"
      ],
      "Resource": "arn:aws:dynamodb:ap-south-1:263953132122:table/migrate"
    },
    {
      "Effect": "Allow",
      "Action": "sts:AssumeRole",
      "Resource": "*"
    },
    {
      "Effect": "Allow",
      "Action": [
        "logs:CreateLogGroup",
        "logs:CreateLogStream",
        "logs:PutLogEvents"
      ],
      "Resource": "arn:aws:logs:ap-south-1:263953132122:log-group:/aws/lambda/migrate:*"
    }
  ]
}
```

5. Name the policy `migrate-lambda` and create it.

## 4. Create the function

1. Open [Lambda in Mumbai](https://ap-south-1.console.aws.amazon.com/lambda/home?region=ap-south-1#/create/function).
2. Author from scratch.
3. Function name: `migrate`
4. Runtime: **Python 3.12**
5. Architecture: **x86_64**
6. Execution role: **Use an existing role**, `migrate-lambda`
7. Create the function.
8. Upload `migrate-lambda.zip` from this folder.
9. Runtime settings, handler: `app.handler.handler`
10. Configuration, general configuration: memory **256 MB**, timeout **2 min 0 sec**.
11. Configuration, environment variables:

| Key | Value |
|---|---|
| `TABLE_NAME` | `migrate` |
| `ADMIN_PASSWORD` | a password you choose |
| `GROQ_API_KEY` | the Groq key in `.env` |
| `GROQ_MODEL` | `openai/gpt-oss-20b` |

Do not commit `.env` or paste the key into this file.

## 5. Open the function URL

1. Configuration, **Function URL**, **Create function URL**.
2. Auth type: **NONE**.
3. Confirm the extra prompt that allows public access. The site still asks for `ADMIN_PASSWORD`.
4. Copy the function URL and open it.

## 6. After it is up

Log in with the password you set. Projects from `http://127.0.0.1:8765` are not copied. Create the client again on this URL, download a new access template, and deploy that template in the client account before **Create this network**.

The old role `Migrate-9e53891a7c8d` only matches the local project. A new project gets a new id and needs a new template.

## 7. Deploy from GitHub (manual)

The workflow `.github/workflows/deploy.yml` deploys the code to the existing `migrate` function. It runs only when someone starts it by hand, and only from `main`. It does not change environment variables, the table, or the function URL.

One-time setup in the repository:

1. **Environment `production`:** Settings, Environments, New environment. Add required reviewers so a second person approves each deploy.
2. **Secret `AWS_DEPLOY_ROLE_ARN`:** the ARN of an IAM role that trusts GitHub's OIDC provider for this repository, with `lambda:UpdateFunctionCode` and `lambda:GetFunction` on `arn:aws:lambda:ap-south-1:263953132122:function:migrate`. Store it as an environment secret on `production`.
3. **Variable `FUNCTION_URL`:** the function URL from section 5, stored as an environment variable on `production`.

To deploy: Actions, **Deploy console**, Run workflow, and choose branch `main`. The run stops if it was started from any other branch.
