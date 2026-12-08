package com.demo.service;

@Service
public class ExportService {
    public ResponseEntity<Resource> export(Long id) {
        String url = ServiceUrls.getExcelServiceUrl("/excel/" + id);
        return webClient.get(url);
    }
}
