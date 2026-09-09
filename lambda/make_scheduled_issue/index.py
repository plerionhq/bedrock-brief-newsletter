"""
Lambda function to automatically generate newsletters every Tuesday evening at 10 PM ET
"""

import boto3
import json
import logging
import time
import os
from datetime import datetime, timezone
from botocore.config import Config
from botocore.exceptions import ClientError

# Configure logging
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Agent configuration
AGENT_ID = os.environ.get("BEDROCK_AGENT_ID")
ALIAS_ID = "TSTALIASID"
REGION = "us-east-1"

# InvokeAgent streams, and a slow action group leaves a long gap between chunks.
# The botocore default of 60s is shorter than a single action group, so the
# client gave up before the agent could report anything. Retries are off because
# InvokeAgent is not idempotent; the agent does its own action-group retries.
AGENT_RUNTIME_CONFIG = Config(
    read_timeout=480, connect_timeout=10, retries={"total_max_attempts": 1}
)
# prepare_agent's wait loop counts only its own sleeps, so an unbounded polling
# client could push the run past the Lambda timeout on its own.
AGENT_CONTROL_CONFIG = Config(
    read_timeout=15, connect_timeout=5, retries={"total_max_attempts": 3}
)

def prepare_agent(client, agent_id):
    """Prepare the latest version of the agent before running it"""
    
    logger.info("Preparing agent...")
    logger.info(f"Agent ID: {agent_id}")
    logger.info(f"Region: {REGION}")
    
    try:
        # Create a DRAFT version of the agent
        response = client.prepare_agent(
            agentId=agent_id
        )
        
        agent_status = response.get('agentStatus')
        agent_version = response.get('agentVersion')
        prepared_at = response.get('preparedAt')
        
        logger.info(f"Agent preparation initiated:")
        logger.info(f"  Status: {agent_status}")
        logger.info(f"  Version: {agent_version}")
        logger.info(f"  Prepared at: {prepared_at}")
        
        # Wait for agent to be prepared
        if agent_status == 'PREPARING':
            logger.info("Waiting for agent to be prepared...")
            max_wait_time = 300  # 5 minutes
            check_interval = 10  # Check every 10 seconds
            # Measure elapsed wall clock, not the sum of our own sleeps. Each
            # get_agent call also takes time, so counting sleeps understated
            # how long this loop could really run.
            deadline = time.monotonic() + max_wait_time

            while time.monotonic() < deadline:
                time.sleep(check_interval)
                wait_time = int(max_wait_time - (deadline - time.monotonic()))
                
                # Check agent status
                agent_response = client.get_agent(agentId=agent_id)
                current_status = agent_response.get('agent', {}).get('agentStatus')
                
                logger.info(f"  Current status: {current_status} (waited {wait_time}s)")
                
                if current_status == 'PREPARED':
                    logger.info("Agent is now prepared and ready to use!")
                    return True
                elif current_status in ['FAILED', 'NOT_PREPARED']:
                    logger.error(f"Agent preparation failed with status: {current_status}")
                    return False
                elif current_status == 'PREPARING':
                    continue
                else:
                    logger.error(f"Unexpected agent status: {current_status}")
                    return False
            
            logger.error("Timeout waiting for agent preparation")
            return False
            
        elif agent_status == 'PREPARED':
            logger.info("Agent is already prepared and ready to use!")
            return True
        else:
            logger.error(f"Agent preparation resulted in unexpected status: {agent_status}")
            return False
            
    except ClientError as e:
        logger.error(f"Client error during agent preparation: {str(e)}")
        return False
    except Exception as e:
        logger.error(f"Unexpected error during agent preparation: {e}")
        return False

# Our action group handlers cannot raise, because the agent requires a
# well-formed response, so they report failure in the text they return.
ACTION_GROUP_ERROR_PREFIX = "Error occurred while"
PUBLISH_ACTION_GROUP = "PublishGhostPostActionGroup"

# Publishing reports a structured result. Requiring the status it sets on
# success is a positive assertion; matching failure wording is a blocklist
# against an open set, and it missed three real outcomes: a null result when
# post creation failed, a created-but-unscheduled draft, and the failure text
# the Bedrock runtime writes itself when the Lambda errors or is throttled.
PUBLISHED_STATUS = "scheduled"


def publish_succeeded(text):
    """True only if publishing reported a scheduled post."""
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return False
    return isinstance(payload, dict) and payload.get("status") == PUBLISHED_STATUS


def invoke_agent(client, agent_id, alias_id, prompt, session_id):
    """Invoke the Bedrock agent and handle streaming response"""
    
    logger.info("Generating newsletter...")
    logger.info(f"Agent ID: {agent_id}")
    logger.info(f"Alias ID: {alias_id}")
    logger.info(f"Session ID: {session_id}")
    logger.info(f"Region: {REGION}")
    
    try:
        response = client.invoke_agent(
            agentId=agent_id,
            agentAliasId=alias_id,
            enableTrace=True,
            sessionId=session_id,
            inputText=prompt,
            streamingConfigurations={
                "applyGuardrailInterval": 20,
                "streamFinalResponse": False
            }
        )
        
        completion = ""
        published = False
        failures = []
        names = {}
        logger.info("Newsletter generation started...")
        
        for event in response.get("completion"):
            # Collect agent output
            if 'chunk' in event:
                chunk = event["chunk"]
                text_chunk = chunk["bytes"].decode()
                completion += text_chunk
            
            # Log trace output
            if 'trace' in event:
                trace_event = event.get("trace")
                trace = trace_event['trace']
                for key, value in trace.items():
                    logger.info("%s: %s", key, value)

                # Read the outcome from the trace, not from the agent's prose.
                # Both halves carry a traceId, so join on it rather than
                # assuming an input is always followed by its own observation.
                orchestration = trace.get('orchestrationTrace', {})
                trace_id = None
                invocation = orchestration.get('invocationInput', {})
                if invocation.get('actionGroupInvocationInput'):
                    trace_id = invocation.get('traceId')
                    names[trace_id] = invocation[
                        'actionGroupInvocationInput'
                    ].get('actionGroupName')

                observation = orchestration.get('observation', {})
                output = observation.get('actionGroupInvocationOutput')
                if output is not None:
                    text = output.get('text', '') or ''
                    name = names.get(observation.get('traceId'), 'unknown')
                    if text.startswith(ACTION_GROUP_ERROR_PREFIX):
                        failures.append(f"{name}: {text}")
                    elif name == PUBLISH_ACTION_GROUP:
                        if publish_succeeded(text):
                            published = True
                            logger.info("Publishing reported: %s", text)
                        else:
                            failures.append(
                                f"{name} did not report a scheduled post: {text}"
                            )
        
        logger.info(f"Newsletter generation completed. Total length: {len(completion)} characters")
        
        return {
            "completion": completion,
            "published": published,
            "failures": failures,
        }
        
    except ClientError as e:
        logger.error(f"Client error: {str(e)}")
        return None

def handler(event, context):
    """Lambda handler function"""
    
    try:
        # Generate a unique session ID
        session_id = f"scheduled-newsletter-{int(datetime.now().timestamp())}"
        
        logger.info(f"Starting scheduled newsletter generation. Session ID: {session_id}")
        
        # Create Bedrock agent runtime client
        client = boto3.client(
            service_name="bedrock-agent-runtime",
            region_name=REGION,
            config=AGENT_RUNTIME_CONFIG,
        )
        
        # Create Bedrock agent client for preparation
        agent_client = boto3.client(
            service_name="bedrock-agent",
            region_name=REGION,
            config=AGENT_CONTROL_CONFIG,
        )
        
        # Prepare the latest version of the agent before running it.
        # Raise on failure so the Lambda Errors metric increments and the
        # CloudWatch alarm / SNS email alert fires (see the CDK stack).
        if not prepare_agent(agent_client, AGENT_ID):
            logger.error("Failed to prepare agent. Exiting.")
            raise RuntimeError(
                f"Failed to prepare Bedrock agent (session_id={session_id})"
            )

        logger.info("Agent preparation completed successfully!")

        # Generate newsletter
        result = invoke_agent(client, AGENT_ID, ALIAS_ID, "Generate a newsletter", session_id)

        if not result:
            logger.error("Failed to generate newsletter")
            raise RuntimeError(
                f"Failed to generate newsletter (session_id={session_id})"
            )

        for failure in result["failures"]:
            logger.error("Action group failed: %s", failure)

        # A final answer is not proof of an issue. The agent returns a
        # well-formed answer when a section fails and nothing is published, so
        # the run is only a success if the publish step actually ran.
        if not result["published"]:
            reported = "; ".join(result["failures"]) or "none reported"
            raise RuntimeError(
                f"Agent finished without publishing the newsletter "
                f"(session_id={session_id}); action group failures: {reported}"
            )

        logger.info("Newsletter generated successfully!")
        return {
            'statusCode': 200,
            'body': json.dumps({
                'message': 'Newsletter generated successfully',
                'session_id': session_id,
                'content_length': len(result["completion"]),
                'timestamp': datetime.now(timezone.utc).isoformat()
            })
        }

    except Exception as e:
        # Re-raise so Lambda records an invocation error (drives the alarm).
        logger.error(f"Unexpected error: {e}")
        raise
