import React, { useEffect, useState } from 'react';
import { ActivityIndicator, ScrollView, StyleSheet, Text, TouchableOpacity, View } from 'react-native';
import { fetchResale } from '../utils/feedLoader';
import { ResaleData, ResaleItem } from '../types/feed';

const man = (won: number) => `${Math.round(won / 10000).toLocaleString()}만`;
const signed = (n: number) => (n > 0 ? '+' : '');

function ResaleCard({ item }: { item: ResaleItem }) {
  const [open, setOpen] = useState(false);
  const color = item.net_return_pct >= 0 ? '#047857' : '#b91c1c';
  return (
    <View style={styles.card}>
      <View style={styles.badgeRow}>
        <Text style={styles.badge}>{item.source === 'onbid' ? '온비드 공매' : '법원경매'}</Text>
        <Text style={styles.badge}>추정</Text>
      </View>
      <Text style={styles.title}>
        {item.region} · {item.complex_name} · {item.floor}층 · {item.area_m2}㎡
      </Text>
      <Text style={styles.price}>
        낙찰 {man(item.winning_bid)} → 이후 실거래 {man(item.resale_price)}
      </Text>
      <Text style={styles.sub}>
        낙찰 {item.result_date} · 거래 {item.resale_date} · 보유(가정) {item.holding_days}일
      </Text>
      <Text style={[styles.yield, { color }]}>
        세후 추정 {signed(item.net_return_pct)}
        {item.net_return_pct}%
      </Text>
      <Text style={styles.warn}>⚠ 인수 보증금 미확인 · 같은 호실인지 확정할 수 없음</Text>
      {item.same_trade_candidates > 1 && (
        <Text style={styles.warn}>
          ⚠ 같은 거래에 맞는 낙찰 호실이 {item.same_trade_candidates}곳 있음
        </Text>
      )}
      <TouchableOpacity onPress={() => setOpen(!open)} accessibilityRole="button">
        <Text style={styles.toggle}>{open ? '계산 내역 닫기 ▴' : '계산 내역 ▾'}</Text>
      </TouchableOpacity>
      {open && (
        <View style={styles.detail}>
          <Text style={styles.sub}>차익 {man(item.resale_price - item.winning_bid)}</Text>
          <Text style={styles.sub}>
            − 취득세 {man(item.acquisition_tax)} ({item.acquisition_tax_rate_pct}%)
          </Text>
          <Text style={styles.sub}>
            − 양도세 {man(item.transfer_tax)} ({item.transfer_tax_rate})
          </Text>
          <Text style={styles.sub}>= 세후 차익 {man(item.net_gain)} (만 원 단위 반올림)</Text>
          <Text style={styles.sub}>반영 안 함: 중개수수료, 법무비, 명도비, 수리비, 대출이자, 인수보증금</Text>
        </View>
      )}
    </View>
  );
}

export default function ResaleScreen() {
  const [data, setData] = useState<ResaleData | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    fetchResale().then((d) => {
      setData(d);
      setLoading(false);
    });
  }, []);

  if (loading) return <ActivityIndicator style={styles.center} />;
  if (!data) return <Text style={styles.center}>복기 자료를 준비 중입니다</Text>;

  const onbidOnly = data.items.every((i) => i.source === 'onbid');
  return (
    <ScrollView contentContainerStyle={styles.container}>
      <View style={styles.notice}>
        <Text style={styles.noticeText}>
          실거래 신고 자료로 추정한 값입니다. 호수가 없어 같은 호실이 아닐 수 있고, 수익을 보장하지 않습니다.
        </Text>
        <Text style={styles.noticeStrong}>
          {onbidOnly ? `온비드 공매 ${data.items.length}건뿐이며 법원경매는 없습니다. ` : ''}
          인수 보증금은 반영하지 않아 실제 수익은 더 적을 수 있습니다.
        </Text>
      </View>
      <Text style={styles.meta}>
        기준일 {data.run_date} · 매칭 {data.matched_total}건 · 세후 수익률 높은 순 · 되팔린 것이 확인된 물건만
      </Text>
      {data.items.length === 0 && <Text style={styles.center}>아직 조건에 맞는 재거래가 없습니다</Text>}
      {data.items.length > 0 && data.items.length < 10 && (
        <Text style={styles.meta}>표본이 적어 순위에 의미를 두기 어렵습니다</Text>
      )}
      {data.items.map((item) => (
        <ResaleCard key={item.id} item={item} />
      ))}
      <View style={styles.card}>
        <Text style={styles.title}>계산 가정 (1주택·개인)</Text>
        {data.tax_assumptions.map((line) => (
          <Text key={line} style={styles.sub}>
            · {line}
          </Text>
        ))}
      </View>
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  container: { padding: 16, width: '100%', maxWidth: 640, alignSelf: 'center' },
  center: { marginTop: 40, textAlign: 'center', color: '#6b7280' },
  notice: { backgroundColor: '#fef3c7', borderRadius: 12, padding: 12, marginBottom: 10 },
  noticeText: { fontSize: 13, color: '#78350f', lineHeight: 19 },
  noticeStrong: { fontSize: 13, color: '#78350f', lineHeight: 19, fontWeight: '700', marginTop: 4 },
  meta: { fontSize: 12, color: '#6b7280', marginBottom: 10 },
  card: { backgroundColor: '#ffffff', borderRadius: 14, padding: 14, marginBottom: 12, borderWidth: 1, borderColor: '#e5e7eb' },
  badgeRow: { flexDirection: 'row', gap: 6, marginBottom: 8 },
  badge: { fontSize: 11, color: '#374151', backgroundColor: '#f3f4f6', borderRadius: 6, paddingHorizontal: 7, paddingVertical: 3, overflow: 'hidden' },
  title: { fontSize: 14, fontWeight: '700', color: '#111827', marginBottom: 6 },
  price: { fontSize: 15, color: '#111827', marginBottom: 4 },
  sub: { fontSize: 12, color: '#4b5563', lineHeight: 19 },
  yield: { fontSize: 22, fontWeight: '800', marginVertical: 8 },
  warn: { fontSize: 12, color: '#92400e', lineHeight: 18 },
  toggle: { fontSize: 13, fontWeight: '700', color: '#2563eb', marginTop: 10 },
  detail: { marginTop: 8 },
});
