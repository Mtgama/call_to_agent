package com.phoneagent.smsbridge;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.provider.Telephony;
import android.telephony.SmsMessage;

public class SmsReceiver extends BroadcastReceiver {
    @Override
    public void onReceive(Context context, Intent intent) {
        if (!Telephony.Sms.Intents.SMS_RECEIVED_ACTION.equals(intent.getAction())) {
            return;
        }
        SmsMessage[] msgs = Telephony.Sms.Intents.getMessagesFromIntent(intent);
        if (msgs == null || msgs.length == 0) {
            return;
        }
        String sender = msgs[0].getDisplayOriginatingAddress();
        if (sender == null || sender.isEmpty()) {
            sender = msgs[0].getOriginatingAddress();
        }
        long ts = msgs[0].getTimestampMillis();
        StringBuilder body = new StringBuilder();
        for (SmsMessage m : msgs) {
            String part = m.getMessageBody();
            if (part != null) {
                body.append(part);
            }
        }
        SmsBridgeService.enqueueIncoming(sender != null ? sender : "", body.toString(), ts);
        context.startService(new Intent(context, SmsBridgeService.class));
    }
}
