import { useState } from 'react';
import { ActivityIndicator, Pressable, ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';
import { SafeAreaProvider, SafeAreaView } from 'react-native-safe-area-context';
import { StatusBar } from 'expo-status-bar';

const API = process.env.EXPO_PUBLIC_API_URL;

export default function App() {
  const [tab, setTab] = useState('submit');
  const [text, setText] = useState('');
  const [phone, setPhone] = useState('');
  const [ward, setWard] = useState('');
  const [tid, setTid] = useState('');
  const [msg, setMsg] = useState('');
  const [busy, setBusy] = useState(false);

  async function call(path, options) {
    setBusy(true); setMsg('');
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), 30000);
    try {
      const r = await fetch(API + path, { ...options, signal: ctl.signal });
      const data = await r.json();
      if (r.ok) return data;
      setMsg(Array.isArray(data.detail) ? data.detail.map(d => d.msg).join('\n') : data.detail);
    } catch {
      setMsg('Cannot reach the server. Check your connection and try again.');
    } finally { clearTimeout(timer); setBusy(false); }
  }

  async function submit() {
    const res = await call('/api/grievances', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source_channel: 'CITIZEN_APP', complaint_text: text, mobile_number: phone,
        ward: ward ? 'WARD-' + ward.padStart(3, '0') : '' }),
    });
    if (res) { setText(''); setPhone(''); setWard(''); setMsg(`Submitted. Your tracking ID is ${res.tracking_id}`); }
  }

  async function track() {
    const res = await call('/api/track/' + encodeURIComponent(tid.trim()));
    if (res) {
      setTid('');
      setMsg(`${res.tracking_id}\n${res.ward}\n` +
        (res.status === 'ROUTED' ? `Routed to ${res.department}` : 'Awaiting officer review'));
    }
  }

  const field = (value, set, placeholder, extra) => (
    <TextInput style={[s.input, extra?.multiline && s.area]} value={value} onChangeText={set}
      placeholder={placeholder} placeholderTextColor="#8a949c" accessibilityLabel={placeholder} {...extra} />
  );

  return (
    <SafeAreaProvider><SafeAreaView style={s.page}>
      <StatusBar style="dark" />
      <Text style={s.title}>CivicTriage</Text>
      <View style={s.tabs}>
        {[['submit', 'Submit grievance'], ['track', 'Track status']].map(([k, label]) => (
          <Pressable key={k} style={[s.tab, tab === k && s.active]} onPress={() => { setTab(k); setMsg(''); }}>
            <Text style={s.tabText}>{label}</Text>
          </Pressable>
        ))}
      </View>
      <ScrollView keyboardShouldPersistTaps="handled">
        {tab === 'submit' ? <>
          {field(text, setText, 'Describe the problem and nearest landmark', { multiline: true, maxLength: 2000 })}
          {field(phone, setPhone, '10-digit mobile number', { keyboardType: 'phone-pad' })}
          {field(ward, v => setWard(v.replace(/\D/g, '')), 'Ward number (1 to 225)', { keyboardType: 'number-pad', maxLength: 3 })}
        </> : field(tid, setTid, 'Tracking ID, e.g. CT-XXXXXXXXXX', { autoCapitalize: 'characters' })}
        <Pressable style={[s.button, busy && s.off]} disabled={busy} onPress={tab === 'submit' ? submit : track}>
          {busy ? <ActivityIndicator color="#fff" /> :
            <Text style={s.buttonText}>{tab === 'submit' ? 'Submit grievance' : 'Check status'}</Text>}
        </Pressable>
        {!!msg && <Text selectable style={s.msg}>{msg}</Text>}
      </ScrollView>
    </SafeAreaView></SafeAreaProvider>
  );
}

const s = StyleSheet.create({
  page: { flex: 1, padding: 20, backgroundColor: '#f3f6f7' },
  title: { fontSize: 28, fontWeight: '700', color: '#0d4f5c', marginBottom: 16 },
  tabs: { flexDirection: 'row', marginBottom: 16 },
  tab: { flex: 1, paddingVertical: 12, alignItems: 'center', borderBottomWidth: 3, borderColor: '#d5dde0' },
  active: { borderColor: '#0d4f5c' },
  tabText: { fontWeight: '600', color: '#17262b' },
  input: { backgroundColor: '#fff', borderWidth: 1, borderColor: '#c3ced2', borderRadius: 8, padding: 14,
    marginBottom: 12, fontSize: 16, color: '#17262b' },
  area: { minHeight: 140, textAlignVertical: 'top' },
  button: { backgroundColor: '#0d4f5c', borderRadius: 8, padding: 16, alignItems: 'center' },
  off: { opacity: 0.6 },
  buttonText: { color: '#fff', fontWeight: '700', fontSize: 16 },
  msg: { marginTop: 16, fontSize: 16, lineHeight: 24, color: '#17262b' },
});
