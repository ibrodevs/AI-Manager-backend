"""Owner's official integration register. No credentials, third-party probes or generic URL fetch."""
SPECS={
 "google_calendar":("Google Calendar","appointment","calendarId","https://developers.google.com/workspace/calendar/api/guides/sync","Отдельный календарь, разрешение calendar.events, запись только в тестовом календаре."),
 "google_sheets":("Google Sheets","lead","spreadsheetId","https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets.values/batchUpdate","Тестовая таблица с ограниченным доступом; OAuth spreadsheets или выбранный документ drive.file."),
 "bitrix24":("Bitrix24","lead","portal","https://apidocs.bitrix24.com/api-reference/crm/universal/crm-item-update.html","Тестовый портал, OAuth CRM, право редактирования выбранной воронки и сделки."),
 "amocrm":("amoCRM","lead","subdomain","https://www.amocrm.ru/developers/content/crm_platform/leads-api","Тестовый аккаунт, одобренная OAuth-интеграция, выбранная тестовая сделка."),
 "altegio":("Altegio / YCLIENTS","appointment","locationId","https://developer.alteg.io/en/b2b-v2/openapi","Выбрать конкретный продукт и location. Для Altegio: партнёрский и пользовательский токены и привязка к тестовой локации; YCLIENTS требует отдельного согласования."),
 "medical":("МИС","appointment","institution","https://hl7.org/fhir/R4/appointment.html","Выбрать конкретную МИС, получить её регламент и тестовый контур с синтетикой. FHIR Appointment — только возможная схема, не подтверждение совместимости."),
 "webhook":("Внешний webhook","lead","receiver","", "Утвердить приёмник, схему события, политику подписи, адрес тестового получателя и допустимые типы данных."),
 "external_rest":("Внешний REST API","lead","system","", "Согласовать клиент, контракт, отдельного пользователя и права; публичный OpenAPI нашего приложения доступен без передачи данных стороннему сервису."),
}
